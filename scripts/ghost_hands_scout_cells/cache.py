"""Content-hashed JSON capsule cache helpers for the research scout."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .constants import DEFAULT_CACHE_TTL_S


def compute_cache_key(
    url: str,
    *,
    mode: str = "auto",
    extra: Mapping[str, Any] | None = None,
) -> str:
    payload = {"url": str(url or "").strip(), "mode": str(mode or "auto").strip().lower()}
    if extra:
        payload["extra"] = dict(extra)
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def read_cache(
    cache_dir: Path | str | None,
    key: str,
    *,
    ttl_s: float = DEFAULT_CACHE_TTL_S,
) -> dict[str, Any] | None:
    if not cache_dir or not key:
        return None
    path = Path(cache_dir) / f"{key}.json"
    if not path.is_file():
        return None
    try:
        if ttl_s >= 0 and (time.time() - path.stat().st_mtime) > ttl_s:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def write_cache(
    cache_dir: Path | str | None,
    key: str,
    value: Mapping[str, Any],
) -> None:
    if not cache_dir or not key:
        return
    try:
        root = Path(cache_dir)
        root.mkdir(parents=True, exist_ok=True)
        (root / f"{key}.json").write_text(
            json.dumps(dict(value), ensure_ascii=False, sort_keys=True),
            encoding="utf-8",
        )
    except Exception:  # noqa: BLE001
        return
