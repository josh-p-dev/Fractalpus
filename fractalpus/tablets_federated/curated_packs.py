"""Curated C5 Arrival Tablet domain packs for Fractalpus.

Provides dense, zero-leakage, budget-compliant (< 4096 bytes canonical JSON)
architectural and pitfall DomainPackTablet definitions for four specialist
engineering domains:
  - ``video_ffmpeg_webgpu``
  - ``ml_cuda``
  - ``cad_3d``
  - ``game_engine``
"""

from __future__ import annotations

from typing import Any

from .schema import DomainPackTablet, MAX_TABLET_BYTES

CURATED_DEFAULT_PUBLISHER = "fractalpus-core"
CURATED_DEFAULT_CREATED_UTC = "2026-01-01T00:00:00Z"
CURATED_DEFAULT_EXPIRY_UTC = "2030-01-01T00:00:00Z"

CURATED_DOMAIN_PACKS: tuple[str, ...] = (
    "video_ffmpeg_webgpu",
    "ml_cuda",
    "cad_3d",
    "game_engine",
)

_PACK_SPECS: dict[str, dict[str, Any]] = {
    "video_ffmpeg_webgpu": {
        "title": "Video FFmpeg + WebGPU Pipeline C5 Arrival Tablet",
        "version": "1.0.0",
        "invariants": (
            "Pin explicit color primaries, transfer, matrix (BT.709 vs BT.601), and range (tv 16-235 vs pc 0-255) on every decode/encode edge.",
            "Normalize VFR inputs to monotonic CFR or pass exact stream timebase PTS through audio resampling without drift.",
            "Align WebGPU copyTexture/buffer row pitch to 256-byte bytesPerRow multiples; separate logical width from padded stride.",
            "Respect GPU adapter limits for maxStorageBufferBindingSize, maxBufferSize, and subgroup width with runtime fallbacks.",
            "Decode HDR PQ (ST.2084) / HLG (ARIB STD-B67) into linear light before tone-mapping; keep alpha mode explicit (straight vs premultiplied).",
        ),
        "pitfalls": (
            "Silent BT.601/BT.709 matrix or limited/full range mismatch washes blacks, crushes shadows, or shifts skin tones.",
            "Dropping or duplicating VFR frames without aresample async sync accumulates progressive audio/video drift.",
            "Long open GOPs and deep B-frame pyramids explode random-access seek latency and decoder reorder memory.",
            "Zero-copy NV12/P010 hardware decode assumes tight plane packing instead of padded stride or explicit chroma siting.",
            "Mixing un-premultiplied RGBA uploads with premultiplied canvas blending produces dark halos on transparent edges.",
        ),
        "checklist": (
            "Probe source color_space, color_transfer, color_primaries, color_range, r_frame_rate, and avg_frame_rate before transcoding.",
            "Enforce closed GOP (-g) and bounded B-frames for seek-sensitive assets; benchmark cold seek latency.",
            "Round copy bytesPerRow up to 256-byte alignment and validate storage binding sizes against adapter.limits.",
            "Verify NV12->RGBA shader conversion handles separate Y/UV strides, chroma siting, and range expansion.",
            "Confirm HDR->SDR tone-mapping and alpha premultiplication on dark, bright, and semi-transparent test frames.",
        ),
        "verifier_hints": (
            "ffprobe shows matching color_space/transfer/primaries/range tags across input and output streams.",
            "Audio/video duration delta and lip-sync offset stay within half a frame on VFR-to-CFR soak clips.",
            "WebGPU validation scope emits zero bytesPerRow alignment or buffer-limit errors.",
            "Deterministic frame-hash check passes for keyframe and mid-GOP seek positions.",
        ),
        "tags": ("video", "ffmpeg", "webgpu", "hdr", "nv12", "vfr"),
    },
    "ml_cuda": {
        "title": "ML + CUDA Training/Inference C5 Arrival Tablet",
        "version": "1.0.0",
        "invariants": (
            "Declare numeric policy explicitly: TF32 flag, BF16 vs FP16 AMP, and dynamic GradScaler for FP16 underflow.",
            "Order cross-stream tensor work with CUDA events and call record_stream so caching allocators never recycle live memory.",
            "Keep pinned host buffers alive until async H2D/D2H copy events complete before reuse or garbage collection.",
            "Guard allocator fragmentation with expandable_segments and bound activation/KV memory via checkpointing or paged blocks.",
            "Wrap distributed NCCL collectives with explicit timeouts, rank-parity assertions, and identical collective call order.",
        ),
        "pitfalls": (
            "Hidden .item(), .cpu(), or print syncs inside training steps serialize streams and collapse GPU utilization.",
            "Using non_blocking=True on unpinned host memory falls back to synchronous copies or corrupts reused buffers.",
            "Leaving CUDA_LAUNCH_BLOCKING enabled in production destroys throughput; reserve it strictly for crash forensics.",
            "Unbounded cuDNN benchmark tuning and nondeterministic atomics break step-to-step reproducibility.",
            "Divergent conditional collectives across ranks stall NCCL indefinitely until watchdog timeout.",
        ),
        "checklist": (
            "Set CUBLAS_WORKSPACE_CONFIG, cudnn.deterministic=True, and cudnn.benchmark=False in reproducible runs.",
            "Audit hot loops for accidental host-device syncs and verify pinned-buffer lifetime across async transfers.",
            "Enable PYTORCH_CUDA_ALLOC_CONF expandable_segments when variable sequence lengths drive OOM fragmentation.",
            "Validate FP16/BF16 loss scaling, grad norm finite checks, and NaN/Inf fail-fast guards.",
            "Configure TORCH_NCCL_BLOCKING_WAIT and finite timeout; test single-rank error propagation cleanly.",
        ),
        "verifier_hints": (
            "Two seeded runs match loss curve within tolerance under deterministic cuDNN/cublas settings.",
            "Profiler trace shows overlapped H2D transfers and no per-step .item() sync bubbles.",
            "Peak allocated vs reserved memory delta stays bounded over variable-length soak batches.",
            "Intentional single-rank fault exits cleanly inside the configured NCCL timeout window.",
        ),
        "tags": ("ml", "cuda", "amp", "nccl", "determinism", "memory"),
    },
    "cad_3d": {
        "title": "CAD / 3D Geometry Pipeline C5 Arrival Tablet",
        "version": "1.0.0",
        "invariants": (
            "Canonicalize handedness and up-axis (RH/LH, Z-up vs Y-up) at ingest via explicit basis matrix; flip winding if det < 0.",
            "Normalize unit scale (mm/cm/in to meters) immediately on import and record the applied factor in metadata.",
            "Require closed shells to stay watertight: edge valence == 2, zero degenerate triangles, and consistent outward normals.",
            "Scale Boolean weld/intersection tolerances proportionally to model bounding box and enforce minimum coplanar offset.",
            "Bound LOD decimation by silhouette/screen-space error and validate UV seam continuity and texel density variance.",
        ),
        "pitfalls": (
            "Negative-determinant mirror transforms invert face winding without flipping normals, turning solids inside out.",
            "Mixing millimeter CAD assemblies with meter glTF/USD scenes silently breaks physics, lighting, and precision.",
            "Coplanar overlapping faces cause Z-fighting and non-robust CSG Boolean sliver triangles.",
            "Double-to-float vertex truncation far from origin introduces coordinate jitter and cracked seams.",
            "Repeated STEP->glTF->USD round-trips accumulate NURBS tessellation drift and drop semantic hierarchy.",
        ),
        "checklist": (
            "Verify axis convention, handedness determinant, and bounding-box physical scale after every format import.",
            "Run manifoldness check: boundary edges, non-manifold edges (valence > 2), zero-area tris, and signed volume.",
            "Apply origin rebasing (float64 subtract before float32 upload) for large-coordinate assemblies.",
            "Measure UV stretch/overlap and tangent-space continuity across seam boundaries before baking normals.",
            "Diff round-trip STEP/glTF/USD geometry via Hausdorff distance, node count, and material slot preservation.",
        ),
        "verifier_hints": (
            "Watertight manifold audit reports zero open edges, zero valence>2 edges, and positive signed volume.",
            "Expected bounding box dimensions match target unit system within tolerance.",
            "LOD silhouette error and round-trip Hausdorff error stay below configured thresholds.",
            "Visual render check confirms no inverted-normal holes or coplanar Z-fighting across camera angles.",
        ),
        "tags": ("cad", "3d", "gltf", "usd", "step", "geometry"),
    },
    "game_engine": {
        "title": "Game Engine Runtime & Netcode C5 Arrival Tablet",
        "version": "1.0.0",
        "invariants": (
            "Drive simulation with a fixed-timestep accumulator, clamp incoming frame dt to avoid spiral-of-death, and interpolate render poses.",
            "Keep per-tick simulation hot paths allocation-free with cache-friendly SoA/archetype ECS layout and preallocated pools.",
            "Isolate deterministic sim state from frame rate, wall-clock time, audio, particles, and unordered hash iteration.",
            "Warm shader PSO caches and budget async asset streaming uploads per frame to eliminate runtime compilation hitches.",
            "Implement tick-indexed input buffering and coyote time inside the sim; keep rollback state fully serializable and checksummed.",
        ),
        "pitfalls": (
            "Variable-dt physics diverges across refresh rates and tunnels fast bodies through thin colliders.",
            "Heap allocations or GC spikes inside fixed update produce periodic frame-time p99 stutter.",
            "Fast-math FMA differences or unseeded RNG cause rollback/lockstep netcode desync across CPU architectures.",
            "Lazy first-use shader compilation and synchronous texture/mesh loads stall main thread for tens of milliseconds.",
            "Mutating gameplay state from animation events or render callbacks breaks headless replay determinism.",
        ),
        "checklist": (
            "Clamp accumulator dt and confirm pause/background resume never triggers catch-up bursts.",
            "Profile p95/p99 frame times and verify zero heap allocations during steady-state fixed update.",
            "Run headless soak tests across varying virtual FPS (30/60/144) asserting identical state checksums.",
            "Pre-warm PSO cache on load and cap per-frame streaming upload bytes/time budget.",
            "Test rollback resimulation with synthetic latency/jitter and assert per-tick state hash equality.",
        ),
        "verifier_hints": (
            "Headless replay soak produces identical tick checksums across 30/60/144 render cadences.",
            "Steady-state update profiler records zero GC/heap allocations inside simulation step.",
            "First-encounter shader and asset streaming tests keep frame-time p99 under budget.",
            "Rollback divergence test restores exact authoritative state hash after misprediction.",
        ),
        "tags": ("game", "ecs", "physics", "determinism", "pso", "netcode"),
    },
}


def list_curated_packs() -> tuple[str, ...]:
    """Return the canonical ordered tuple of curated domain pack names."""
    return CURATED_DOMAIN_PACKS


def get_curated_tablet(
    domain_pack: str,
    *,
    publisher_id: str = CURATED_DEFAULT_PUBLISHER,
    created_utc: str = CURATED_DEFAULT_CREATED_UTC,
    expiry_utc: str = CURATED_DEFAULT_EXPIRY_UTC,
) -> DomainPackTablet:
    """Build and return the curated C5 Arrival Tablet for ``domain_pack``.

    Raises ``KeyError`` if ``domain_pack`` is not a curated pack.
    """
    if domain_pack not in _PACK_SPECS:
        known = ", ".join(CURATED_DOMAIN_PACKS)
        raise KeyError(
            f"Unknown curated domain pack {domain_pack!r}; expected one of: {known}"
        )
    spec = _PACK_SPECS[domain_pack]
    return DomainPackTablet.create(
        domain_pack=domain_pack,
        title=spec["title"],
        publisher_id=publisher_id,
        version=spec["version"],
        created_utc=created_utc,
        expiry_utc=expiry_utc,
        invariants=spec["invariants"],
        pitfalls=spec["pitfalls"],
        checklist=spec["checklist"],
        verifier_hints=spec["verifier_hints"],
        tags=spec["tags"],
        metadata={
            "curation": "fractalpus-core",
            "arrival_class": "c5",
            "pack_tier": "curated",
        },
        max_bytes=MAX_TABLET_BYTES,
    )


def build_all_curated_tablets(
    *,
    publisher_id: str = CURATED_DEFAULT_PUBLISHER,
    created_utc: str = CURATED_DEFAULT_CREATED_UTC,
    expiry_utc: str = CURATED_DEFAULT_EXPIRY_UTC,
) -> dict[str, DomainPackTablet]:
    """Build and return all curated domain pack tablets keyed by pack name."""
    return {
        pack: get_curated_tablet(
            pack,
            publisher_id=publisher_id,
            created_utc=created_utc,
            expiry_utc=expiry_utc,
        )
        for pack in CURATED_DOMAIN_PACKS
    }


__all__ = [
    "CURATED_DEFAULT_CREATED_UTC",
    "CURATED_DEFAULT_EXPIRY_UTC",
    "CURATED_DEFAULT_PUBLISHER",
    "CURATED_DOMAIN_PACKS",
    "build_all_curated_tablets",
    "get_curated_tablet",
    "list_curated_packs",
]
