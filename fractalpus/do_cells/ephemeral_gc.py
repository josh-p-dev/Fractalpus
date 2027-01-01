"""Ephemeral pack deduplication, usage promotion, and TTL garbage collection cell (GEN3-FM-03).

Provides a drop-in ``post_route`` cell and ``EphemeralPackRegistry`` for tracking
ephemeral packs with atomic JSON persistence, explicit similarity backends,
usage-driven promotion to canonical status, and TTL-based garbage collection.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any

CELL_META: dict[str, Any] = {
    "name": "ephemeral_gc",
    "phase": "post_route",
    "priority": 30,
}

DEDUP_SIMILARITY_THRESHOLD = 0.88
EPHEMERAL_TTL_DAYS = 7
CANONICAL_MIN_USAGE = 3
CANONICAL_MIN_SUCCESS_RATE = 0.90

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def lexical_cosine_similarity(a: str, b: str) -> float:
    """Compute pure-stdlib cosine similarity over lowercase alphanumeric tokens.

    ONLY for callers/tests that explicitly pass ``similarity_fn=lexical_cosine_similarity``;
    NEVER silently substituted for hosted ``jev-1.16.0``!
    """
    tokens_a = _TOKEN_RE.findall(a.lower())
    tokens_b = _TOKEN_RE.findall(b.lower())
    if not tokens_a or not tokens_b:
        return 0.0

    counts_a = Counter(tokens_a)
    counts_b = Counter(tokens_b)
    common = set(counts_a) & set(counts_b)
    dot = sum(counts_a[tok] * counts_b[tok] for tok in common)
    norm_a = math.sqrt(sum(v * v for v in counts_a.values()))
    norm_b = math.sqrt(sum(v * v for v in counts_b.values()))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return float(dot / (norm_a * norm_b))


def _normalize_whitespace(text: str) -> str:
    return " ".join(text.lower().split())


def _ensure_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON atomically via temp file + flush + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _extract_jev_score(answer: Any) -> float | None:
    """Extract a numeric score in [0.0, 1.0] from a Jev S1 decision answer."""
    if isinstance(answer, (int, float)) and not isinstance(answer, bool):
        val = float(answer)
        if math.isfinite(val):
            return max(0.0, min(1.0, val))
        return None

    if isinstance(answer, dict):
        for key in ("similarity", "score", "value", "probability"):
            if key in answer:
                extracted = _extract_jev_score(answer[key])
                if extracted is not None:
                    return extracted
        if "answers" in answer and isinstance(answer["answers"], list) and answer["answers"]:
            return _extract_jev_score(answer["answers"][0])
        if len(answer) == 1:
            return _extract_jev_score(next(iter(answer.values())))
    return None


def _score_with_hosted_jev(intent_a: str, intent_b: str) -> float | None:
    """Attempt hosted ``jev-1.16.0`` similarity scoring via ``ask_s1_pack``."""
    try:
        from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack
    except Exception:
        return None

    question = {
        "id": "similarity",
        "type": "score",
        "prompt": (
            "Rate semantic equivalence between intent_a and intent_b from 0.0 "
            "(completely unrelated) to 1.0 (same intent, parameterizable)."
        ),
        "min": 0.0,
        "max": 1.0,
    }
    try:
        decision = ask_s1_pack(
            {"intent_a": intent_a, "intent_b": intent_b},
            [question],
            caller_scope="fractalpus.do_cells.ephemeral_gc",
        )
    except Exception:
        return None

    if getattr(decision, "status", None) in {"error", "skipped", "failed"}:
        return None
    return _extract_jev_score(getattr(decision, "answer", None))


def _make_pack_id(intent: str, existing: dict[str, dict[str, Any]]) -> str:
    """Generate a deterministic unique pack identifier."""
    digest = hashlib.sha256(_normalize_whitespace(intent).encode("utf-8")).hexdigest()[:12]
    candidate = f"pack_{digest}"
    if candidate not in existing:
        return candidate
    suffix = 1
    while f"{candidate}_{suffix}" in existing:
        suffix += 1
    return f"{candidate}_{suffix}"


def _merge_pack_spec(existing_spec: dict[str, Any], incoming_spec: dict[str, Any]) -> dict[str, Any]:
    """Merge incoming pack spec keys/parameters into an existing pack spec."""
    merged = dict(existing_spec)
    for key, value in incoming_spec.items():
        if key == "parameters" and isinstance(merged.get(key), dict) and isinstance(value, dict):
            params = dict(merged[key])
            params.update(value)
            merged[key] = params
        else:
            merged[key] = value
    return merged


class EphemeralPackRegistry:
    """Atomic filesystem registry for ephemeral packs, deduplication, and GC."""

    def __init__(self, store_dir: Path) -> None:
        self.store_dir = Path(store_dir)
        self.registry_path = self.store_dir / "ephemeral_registry.json"
        self.packs_dir = self.store_dir / "packs"

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self.registry_path.exists():
            return {}
        raw = json.loads(self.registry_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        packs = raw.get("packs")
        if isinstance(packs, dict):
            return dict(packs)
        return {}

    def _save(self, packs: dict[str, dict[str, Any]]) -> None:
        self.store_dir.mkdir(parents=True, exist_ok=True)
        self.packs_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(self.registry_path, {"packs": packs})
        for pack_id, pack in packs.items():
            _atomic_write_json(self.packs_dir / f"{pack_id}.json", pack)

    def _score_against_existing(
        self,
        intent: str,
        packs: dict[str, dict[str, Any]],
        *,
        similarity_fn: Callable[[str, str], float] | None,
    ) -> tuple[str | None, float, str, str | None]:
        """Return ``(best_pack_id, best_similarity, similarity_backend, intelligence_status)``."""
        intelligence_status: str | None = None
        if similarity_fn is not None:
            backend = "pluggable"
        elif os.environ.get("JEV_API_KEY"):
            backend = "jev-1.16.0"
        else:
            backend = "exact_only_intelligence_unavailable"
            intelligence_status = "INTELLIGENCE_UNAVAILABLE"

        best_id: str | None = None
        best_sim = 0.0
        had_jev_error = False
        had_jev_success = False

        for pack_id, pack in packs.items():
            existing_intent = str(pack.get("intent", ""))
            if similarity_fn is not None:
                sim = float(similarity_fn(intent, existing_intent))
            elif backend == "jev-1.16.0":
                jev_sim = _score_with_hosted_jev(intent, existing_intent)
                if jev_sim is None:
                    had_jev_error = True
                    continue
                had_jev_success = True
                sim = jev_sim
            else:
                sim = (
                    1.0
                    if _normalize_whitespace(intent) == _normalize_whitespace(existing_intent)
                    else 0.0
                )

            if sim > best_sim:
                best_sim = sim
                best_id = pack_id

        if had_jev_error:
            intelligence_status = "INTELLIGENCE_UNAVAILABLE"
            if had_jev_success:
                backend = "jev_partial_error"
            else:
                backend = "jev_error"
                best_id = None
                best_sim = 0.0

        return best_id, best_sim, backend, intelligence_status

    def register_or_parameterize(
        self,
        intent: str,
        pack_spec: dict[str, Any],
        *,
        similarity_fn: Callable[[str, str], float] | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Register a new ephemeral pack or parameterize an existing similar pack."""
        now = _ensure_utc(now_utc)
        packs = self._load()

        best_id, best_sim, backend, intelligence_status = self._score_against_existing(
            intent,
            packs,
            similarity_fn=similarity_fn,
        )

        if best_id is not None and best_sim >= DEDUP_SIMILARITY_THRESHOLD:
            pack = dict(packs[best_id])
            variants = list(pack.get("variants", []))
            if intent not in variants:
                variants.append(intent)
            pack["variants"] = variants
            existing_spec = pack.get("pack_spec")
            base_spec = dict(existing_spec) if isinstance(existing_spec, dict) else {}
            pack["pack_spec"] = _merge_pack_spec(base_spec, dict(pack_spec))
            packs[best_id] = pack
            self._save(packs)
            result: dict[str, Any] = {
                "action": "parameterized",
                "pack_id": best_id,
                "similarity": best_sim,
                "similarity_backend": backend,
                "pack": pack,
                "total_packs": len(packs),
            }
            if intelligence_status is not None:
                result["intelligence_status"] = intelligence_status
            return result

        pack_id = _make_pack_id(intent, packs)
        expiry = now + timedelta(days=EPHEMERAL_TTL_DAYS)
        new_pack: dict[str, Any] = {
            "pack_id": pack_id,
            "tier": "ephemeral",
            "intent": intent,
            "created_utc": now.isoformat(),
            "expiry_utc": expiry.isoformat(),
            "usage_count": 0,
            "success_count": 0,
            "success_rate": 0.0,
            "variants": [intent],
            "pack_spec": dict(pack_spec),
        }
        packs[pack_id] = new_pack
        self._save(packs)
        result = {
            "action": "registered",
            "pack_id": pack_id,
            "similarity": best_sim,
            "similarity_backend": backend,
            "pack": new_pack,
            "total_packs": len(packs),
        }
        if intelligence_status is not None:
            result["intelligence_status"] = intelligence_status
        return result

    def record_usage(self, pack_id: str, success: bool) -> dict[str, Any]:
        """Record a pack invocation outcome and auto-promote when thresholds are met."""
        packs = self._load()
        if pack_id not in packs:
            raise KeyError(pack_id)

        pack = dict(packs[pack_id])
        usage_count = int(pack.get("usage_count", 0)) + 1
        success_count = int(pack.get("success_count", 0)) + (1 if success else 0)
        success_rate = success_count / usage_count

        pack["usage_count"] = usage_count
        pack["success_count"] = success_count
        pack["success_rate"] = success_rate

        if (
            pack.get("tier") == "ephemeral"
            and usage_count >= CANONICAL_MIN_USAGE
            and success_rate >= CANONICAL_MIN_SUCCESS_RATE
        ):
            pack["tier"] = "canonical"
            pack["promoted_utc"] = datetime.now(timezone.utc).isoformat()

        packs[pack_id] = pack
        self._save(packs)
        return pack

    def run_gc(self, now_utc: datetime | None = None) -> dict[str, Any]:
        """Delete expired low-usage ephemeral packs while keeping canonical and active ones."""
        now = _ensure_utc(now_utc)
        packs = self._load()
        deleted_ids: list[str] = []
        kept_ids: list[str] = []
        remaining: dict[str, dict[str, Any]] = {}

        for pack_id, pack in packs.items():
            tier = pack.get("tier")
            usage_count = int(pack.get("usage_count", 0))
            expiry_raw = pack.get("expiry_utc")
            is_expired = False
            if isinstance(expiry_raw, str):
                try:
                    expiry_dt = _ensure_utc(datetime.fromisoformat(expiry_raw))
                    is_expired = now >= expiry_dt
                except ValueError:
                    is_expired = False

            if tier == "ephemeral" and usage_count < CANONICAL_MIN_USAGE and is_expired:
                deleted_ids.append(pack_id)
                pack_file = self.packs_dir / f"{pack_id}.json"
                if pack_file.exists():
                    try:
                        pack_file.unlink()
                    except OSError:
                        pass
            else:
                kept_ids.append(pack_id)
                remaining[pack_id] = pack

        self._save(remaining)
        return {"deleted": deleted_ids, "kept": kept_ids}

    def list_packs(self) -> dict[str, dict[str, Any]]:
        """Return a copy of all registered packs keyed by ``pack_id``."""
        return self._load()


def handle(ctx: dict[str, Any]) -> dict[str, Any]:
    """Post-route cell entry point: runs GC when requested with a store/ops directory."""
    store = ctx.get("store_dir") or ctx.get("ops_dir")
    if store and ctx.get("run_gc"):
        registry = EphemeralPackRegistry(Path(store))
        result = registry.run_gc(now_utc=ctx.get("now_utc"))
        return {"cell": "ephemeral_gc", "ok": True, "action": "gc", **result}
    return {"cell": "ephemeral_gc", "ok": True, "action": "noop"}
