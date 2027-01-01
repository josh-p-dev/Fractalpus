"""Pure-stdlib S0 SubstrateManifestV1 generator (<50ms, bounded tail-seek)."""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import math
import os
import tempfile
from pathlib import Path
from typing import Any

from smartscript_depot.constitution.substrate import (
    SubstrateDiffResult,
    capture_substrate_manifest,
    dedup_fingerprint,
    diff_substrate_manifests,
)
from smartscript_depot.constitution.substrate import (
    SubstrateManifestV1 as DepotSubstrateManifestV1,
)

SCHEMA_VERSION: str = "SubstrateManifestV1"
DEFAULT_MANIFEST_REL: str = ".ops/substrate_manifest.json"
DEFAULT_MAX_TAIL_BYTES: int = 262_144

_MODEL_ROLES: tuple[str, ...] = (
    "l0",
    "l1",
    "l2",
    "l3",
    "worker",
    "jev",
    "embedded_llm",
)


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _load_config_safe(repo_root: Path) -> dict[str, Any]:
    """Load merged Fractalpus config via fractalpus.config_loader with safe fallback."""
    try:
        from scripts import config_loader  # type: ignore[import-not-found]
    except ImportError:
        try:
            import config_loader  # type: ignore[import-not-found]
        except ImportError:
            return {}
    try:
        loader = getattr(config_loader, "load_config", None)
        if callable(loader):
            cfg = loader(cwd=repo_root)
            return cfg if isinstance(cfg, dict) else {}
        fallback = getattr(config_loader, "_FALLBACK_DEFAULTS", None)
        return dict(fallback) if isinstance(fallback, dict) else {}
    except Exception:
        fallback = getattr(config_loader, "_FALLBACK_DEFAULTS", None)
        return dict(fallback) if isinstance(fallback, dict) else {}


def _read_jsonl_tail(path: Path, max_tail_bytes: int = DEFAULT_MAX_TAIL_BYTES) -> list[dict[str, Any]]:
    """Read JSONL dict records from at most the last ``max_tail_bytes`` of ``path``."""
    records: list[dict[str, Any]] = []
    if max_tail_bytes <= 0:
        return records
    try:
        file_size = path.stat().st_size
        if file_size <= 0:
            return records
        offset = max(0, file_size - max_tail_bytes)
        with path.open("rb") as fh:
            if offset > 0:
                fh.seek(offset)
            chunk = fh.read()
    except OSError:
        return records

    if offset > 0:
        nl = chunk.find(b"\n")
        if nl == -1:
            return records
        chunk = chunk[nl + 1 :]

    text = chunk.decode("utf-8", errors="replace")
    text = text.removeprefix("\ufeff")

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _to_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fval = float(value)
    return fval if math.isfinite(fval) else None


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 4)


def _avg(values: list[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 8)


def _extract_models_and_windows(cfg: dict[str, Any]) -> tuple[dict[str, str], dict[str, int]]:
    raw_models = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
    models: dict[str, str] = {}
    for role in _MODEL_ROLES:
        val = raw_models.get(role)
        if isinstance(val, str) and val.strip():
            models[role] = val.strip()

    raw_budgets = cfg.get("shift_budgets") if isinstance(cfg.get("shift_budgets"), dict) else {}
    context_windows: dict[str, int] = {}
    cw = raw_budgets.get("context_window_tokens")
    if isinstance(cw, int) and not isinstance(cw, bool) and cw > 0:
        context_windows["default"] = cw
        context_windows["context_window_tokens"] = cw
    return models, context_windows


def _collect_s1_metrics(
    repo_root: Path,
    max_tail_bytes: int,
    sources: list[str],
) -> tuple[list[float], list[float], str | None]:
    latencies: list[float] = []
    costs: list[float] = []
    observed_model: str | None = None

    for rel in (".ops/jev_outcomes.jsonl", ".ops/jev_receipts.jsonl"):
        path = repo_root / rel
        if not path.is_file():
            continue
        records = _read_jsonl_tail(path, max_tail_bytes=max_tail_bytes)
        if not records:
            continue
        sources.append(rel)
        for rec in records:
            lat = _to_finite_float(rec.get("latency_ms"))
            if lat is not None and lat >= 0.0:
                latencies.append(lat)
            for cost_key in ("cost_usd_est", "cost_usd", "cost_per_1m"):
                cost = _to_finite_float(rec.get(cost_key))
                if cost is not None and cost >= 0.0:
                    costs.append(cost)
                    break
            if observed_model is None:
                m = rec.get("answered_model") or rec.get("requested_model") or rec.get("model")
                if isinstance(m, str) and m.strip():
                    observed_model = m.strip()
    return latencies, costs, observed_model


def _collect_s2a_metrics(
    repo_root: Path,
    max_tail_bytes: int,
    sources: list[str],
) -> tuple[list[float], list[float]]:
    latencies: list[float] = []
    costs_per_1m: list[float] = []
    rel = ".ops/routing_ledger.jsonl"
    path = repo_root / rel
    if not path.is_file():
        return latencies, costs_per_1m

    records = _read_jsonl_tail(path, max_tail_bytes=max_tail_bytes)
    if not records:
        return latencies, costs_per_1m

    sources.append(rel)
    for rec in records:
        lat = _to_finite_float(rec.get("latency_ms"))
        if lat is None:
            jev_sig = rec.get("jev_signals")
            if isinstance(jev_sig, dict):
                pareto = jev_sig.get("pareto_bandit")
                if isinstance(pareto, dict):
                    lat = _to_finite_float(pareto.get("cpu_route_ms"))
        if lat is not None and lat >= 0.0:
            latencies.append(lat)

        for cost_key in ("cost_per_1m_input_usd", "cost_usd"):
            cost = _to_finite_float(rec.get(cost_key))
            if cost is not None and cost >= 0.0:
                costs_per_1m.append(cost)
                break
    return latencies, costs_per_1m


def _collect_native_organs(
    repo_root: Path,
    max_tail_bytes: int,
    sources: list[str],
) -> dict[str, Any]:
    live_capabilities: set[str] = set()
    live_execution_count = 0
    native_crate_live = False

    rel = ".ops/capability_ledger.jsonl"
    path = repo_root / rel
    if path.is_file():
        records = _read_jsonl_tail(path, max_tail_bytes=max_tail_bytes)
        if records:
            sources.append(rel)
            for rec in records:
                if rec.get("provenance") != "live_execution":
                    continue
                live_execution_count += 1
                cap_id = rec.get("capability_id") or rec.get("organ_id")
                if isinstance(cap_id, str) and cap_id.strip():
                    cap = cap_id.strip()
                    live_capabilities.add(cap)
                    if "native" in cap.lower() or "rust" in cap.lower():
                        native_crate_live = True

    native_crate_present = (
        (repo_root / "rust" / "Cargo.toml").is_file()
        or (repo_root / "crates").is_dir()
        or (repo_root / "Cargo.toml").is_file()
    )
    return {
        "live_execution_count": live_execution_count,
        "live_capabilities": sorted(live_capabilities),
        "live_capability_count": len(live_capabilities),
        "native_crate_present": native_crate_present,
        "native_crate_live": native_crate_live,
    }


def _compute_manifest_sha256(payload: dict[str, Any]) -> str:
    canonical_payload = {
        k: v for k, v in payload.items() if k not in ("generated_utc", "manifest_sha256")
    }
    raw = json.dumps(
        canonical_payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def validate_substrate_manifest(manifest: Any) -> dict[str, Any]:
    """Validate a SubstrateManifestV1 mapping fail-closed and return it as a dict."""
    if not isinstance(manifest, dict):
        raise TypeError(f"SubstrateManifestV1 must be a dict, got {type(manifest).__name__}")
    schema_version = manifest.get("schema_version")
    if schema_version != SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported schema_version {schema_version!r}; expected {SCHEMA_VERSION!r}"
        )
    for mapping_key in ("models", "context_windows", "latency_and_cost", "native_organs"):
        if mapping_key in manifest and not isinstance(manifest[mapping_key], dict):
            raise ValueError(
                f"SubstrateManifestV1 field {mapping_key!r} must be a dict"
            )
    if "sources" in manifest and not isinstance(manifest["sources"], list):
        raise ValueError("SubstrateManifestV1 field 'sources' must be a list")
    digest = manifest.get("manifest_sha256")
    if digest is not None:
        if not isinstance(digest, str) or len(digest) != 64:
            raise ValueError(
                f"SubstrateManifestV1 field 'manifest_sha256' must be a 64-hex string, got {digest!r}"
            )
        try:
            int(digest, 16)
        except ValueError as exc:
            raise ValueError(
                f"SubstrateManifestV1 field 'manifest_sha256' is not valid hex: {digest!r}"
            ) from exc
        expected = _compute_manifest_sha256(manifest)
        if digest.lower() != expected:
            raise ValueError(
                f"SubstrateManifestV1 manifest_sha256 mismatch: "
                f"declared={digest!r}, computed={expected!r}"
            )
    return manifest


def build_substrate_manifest(
    repo_root: Path,
    *,
    max_tail_bytes: int = DEFAULT_MAX_TAIL_BYTES,
) -> dict[str, Any]:
    """Build a deterministic SubstrateManifestV1 dictionary using bounded tail-seeks."""
    root = Path(repo_root)
    sources: list[str] = []

    cfg = _load_config_safe(root)
    if cfg:
        sources.append("scripts/config_loader.py")
    models, context_windows = _extract_models_and_windows(cfg)

    s1_latencies, s1_costs, observed_jev_model = _collect_s1_metrics(
        root, max_tail_bytes=max_tail_bytes, sources=sources
    )
    if "jev" not in models and observed_jev_model:
        models["jev"] = observed_jev_model

    s2a_latencies, s2a_costs = _collect_s2a_metrics(
        root, max_tail_bytes=max_tail_bytes, sources=sources
    )
    native_organs = _collect_native_organs(root, max_tail_bytes=max_tail_bytes, sources=sources)

    latency_and_cost: dict[str, Any] = {
        "s1_p95_latency_ms": _percentile(s1_latencies, 95.0),
        "s1_sample_count": len(s1_latencies),
        "s1_cost_usd_avg": _avg(s1_costs),
        "s2a_p95_latency_ms": _percentile(s2a_latencies, 95.0),
        "s2a_sample_count": len(s2a_latencies),
        "s2a_cost_per_1m_input_usd": _avg(s2a_costs),
    }

    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": _utc_now_iso(),
        "models": models,
        "context_windows": context_windows,
        "latency_and_cost": latency_and_cost,
        "native_organs": native_organs,
        "sources": sources,
    }
    manifest["manifest_sha256"] = _compute_manifest_sha256(manifest)
    return manifest


def write_substrate_manifest(
    repo_root: Path,
    output_path: Path | None = None,
) -> tuple[dict[str, Any], Path]:
    """Build and atomically write SubstrateManifestV1 via tempfile + os.replace."""
    root = Path(repo_root)
    target = Path(output_path) if output_path is not None else root / DEFAULT_MANIFEST_REL
    target.parent.mkdir(parents=True, exist_ok=True)
    manifest = build_substrate_manifest(root)
    encoded = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")

    fd, tmp_name = tempfile.mkstemp(prefix=".substrate_manifest_", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return manifest, target


def extract_flat_metrics(manifest: dict[str, Any]) -> dict[str, Any]:
    """Flatten SubstrateManifestV1 into non-None scalar metric keys for reopen_radar."""
    if not isinstance(manifest, dict):
        raise TypeError(f"SubstrateManifestV1 must be a dict, got {type(manifest).__name__}")
    schema_version = manifest.get("schema_version")
    if schema_version is not None and schema_version != SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported schema_version {schema_version!r}; expected {SCHEMA_VERSION!r}"
        )
    flat: dict[str, Any] = {}

    def _put(key: str, value: Any) -> None:
        if value is None:
            return
        if isinstance(value, (int, float, bool, str)):
            flat[key] = value

    lc = manifest.get("latency_and_cost")
    if isinstance(lc, dict):
        s1_p95 = lc.get("s1_p95_latency_ms")
        _put("s1.p95_latency_ms", s1_p95)
        _put("s1_p95_latency_ms", s1_p95)
        _put("s1_sample_count", lc.get("s1_sample_count"))
        _put("s1_cost_usd_avg", lc.get("s1_cost_usd_avg"))
        _put("s1.cost_usd_avg", lc.get("s1_cost_usd_avg"))

        s2a_p95 = lc.get("s2a_p95_latency_ms")
        _put("s2a.p95_latency_ms", s2a_p95)
        _put("s2a_p95_latency_ms", s2a_p95)
        _put("s2a_sample_count", lc.get("s2a_sample_count"))
        _put("s2a_cost_per_1m_input_usd", lc.get("s2a_cost_per_1m_input_usd"))
        _put("s2a.cost_per_1m_input_usd", lc.get("s2a_cost_per_1m_input_usd"))

    cw = manifest.get("context_windows")
    if isinstance(cw, dict):
        default_cw = cw.get("context_window_tokens") or cw.get("default")
        _put("context_window", default_cw)
        _put("context_window_tokens", default_cw)

    organs = manifest.get("native_organs")
    if isinstance(organs, dict):
        _put("native_crate_present", organs.get("native_crate_present"))
        _put("native_crate_live", organs.get("native_crate_live"))
        _put("capability_live_execution_count", organs.get("live_execution_count"))
        _put("capability_live_count", organs.get("live_capability_count"))

    models = manifest.get("models")
    if isinstance(models, dict):
        for role, slug in models.items():
            if isinstance(slug, str) and slug.strip():
                _put(f"config.models.{role}", slug.strip())

    _put("manifest_sha256", manifest.get("manifest_sha256"))
    return flat


def to_depot_substrate_manifest(manifest: dict[str, Any]) -> DepotSubstrateManifestV1:
    """Convert a Fractalpus SubstrateManifestV1 dict into upstream Depot SubstrateManifestV1."""
    if not isinstance(manifest, dict):
        raise TypeError(f"SubstrateManifestV1 must be a dict, got {type(manifest).__name__}")
    schema_version = manifest.get("schema_version")
    if schema_version is not None and schema_version != SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported schema_version {schema_version!r}; expected {SCHEMA_VERSION!r}"
        )
    models_raw = manifest.get("models") if isinstance(manifest.get("models"), dict) else {}
    models = {str(k): str(v) for k, v in models_raw.items() if isinstance(v, str) and v.strip()}

    lc = manifest.get("latency_and_cost") if isinstance(manifest.get("latency_and_cost"), dict) else {}
    latency_p95_ms: dict[str, float] = {}
    cost_per_1m_usd: dict[str, float] = {}
    for key, val in lc.items():
        num = _to_finite_float(val)
        if num is None or num < 0.0:
            continue
        if "latency_ms" in key:
            latency_p95_ms[key] = num
        elif "cost" in key:
            cost_per_1m_usd[key] = num

    organs_raw = manifest.get("native_organs") if isinstance(manifest.get("native_organs"), dict) else {}
    caps = organs_raw.get("live_capabilities")
    effective_organs = tuple(str(c) for c in caps) if isinstance(caps, (list, tuple)) else ()

    return capture_substrate_manifest(
        models=models,
        latency_p95_ms=latency_p95_ms,
        cost_per_1m_usd=cost_per_1m_usd,
        effective_organs=effective_organs,
    )


__all__ = [
    "DEFAULT_MANIFEST_REL",
    "DEFAULT_MAX_TAIL_BYTES",
    "SCHEMA_VERSION",
    "DepotSubstrateManifestV1",
    "SubstrateDiffResult",
    "build_substrate_manifest",
    "capture_substrate_manifest",
    "dedup_fingerprint",
    "diff_substrate_manifests",
    "extract_flat_metrics",
    "to_depot_substrate_manifest",
    "validate_substrate_manifest",
    "write_substrate_manifest",
]
