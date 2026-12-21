"""CLI helper for caching and verifying shift brief file digests."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys

SCHEMA = "shift_brief_cache/v1"
CHUNK_SIZE = 65536


def _emit(payload: dict) -> None:
    print(json.dumps(payload, indent=2))


def _hash_file(path: Path) -> tuple[str, int]:
    hasher = hashlib.sha256()
    total_bytes = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
            total_bytes += len(chunk)
    return hasher.hexdigest(), total_bytes


def _combined_digest(files: list[dict]) -> str:
    manifest = "".join(f"{e['path']}\0{e['sha256']}\n" for e in files)
    return hashlib.sha256(manifest.encode("utf-8")).hexdigest()


def _scan_files(raw_paths: list[str]) -> tuple[list[dict], list[str]]:
    unique_paths: dict[str, Path] = {}
    for raw in raw_paths:
        path = Path(raw)
        key = path.as_posix()
        if key not in unique_paths:
            unique_paths[key] = path

    entries: list[dict] = []
    missing: list[str] = []
    for key in sorted(unique_paths):
        path = unique_paths[key]
        if not path.is_file():
            missing.append(key)
            continue
        sha256, size = _hash_file(path)
        entries.append({"path": key, "sha256": sha256, "bytes": size})
    return entries, sorted(missing)


def _cmd_compute(args: argparse.Namespace) -> int:
    entries, missing = _scan_files(args.files)
    if missing:
        _emit(
            {
                "schema": SCHEMA,
                "status": "error",
                "error": "missing_file",
                "missing": missing,
            }
        )
        return 1

    payload = {
        "schema": SCHEMA,
        "digest": _combined_digest(entries),
        "files": entries,
    }
    rendered = json.dumps(payload, indent=2)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")

    print(rendered)
    return 0


def _load_cache(cache_path: Path) -> tuple[dict | None, str | None]:
    if not cache_path.exists():
        return None, "missing_cache"
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, "invalid_cache"

    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        return None, "invalid_cache"

    files = data.get("files")
    if not isinstance(files, list):
        return None, "invalid_cache"

    for item in files:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("path"), str)
            or not isinstance(item.get("sha256"), str)
        ):
            return None, "invalid_cache"

    return data, None


def _cmd_check(args: argparse.Namespace) -> int:
    cache_data, error_reason = _load_cache(Path(args.cache))
    if error_reason is not None or cache_data is None:
        _emit(
            {
                "schema": SCHEMA,
                "status": "miss",
                "reason": error_reason,
                "changed": [],
            }
        )
        return 1

    current_files, missing = _scan_files(args.files)
    if missing:
        _emit(
            {
                "schema": SCHEMA,
                "status": "miss",
                "reason": "missing_file",
                "missing": missing,
                "changed": missing,
            }
        )
        return 1

    current_digest = _combined_digest(current_files)
    cached_digest = cache_data.get("digest")
    cached_map = {item["path"]: item["sha256"] for item in cache_data["files"]}
    current_map = {item["path"]: item["sha256"] for item in current_files}
    changed = sorted(
        key
        for key in set(cached_map) | set(current_map)
        if cached_map.get(key) != current_map.get(key)
    )

    if not changed and cached_digest == current_digest:
        _emit(
            {
                "schema": SCHEMA,
                "status": "hit",
                "digest": current_digest,
                "files": current_files,
            }
        )
        return 0

    _emit(
        {
            "schema": SCHEMA,
            "status": "miss",
            "reason": "changed",
            "digest": current_digest,
            "cached_digest": cached_digest,
            "changed": changed,
            "files": current_files,
        }
    )
    return 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compute and verify SHA-256 digests for shift brief files."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    compute_parser = subparsers.add_parser("compute", help="Compute file digests.")
    compute_parser.add_argument("--out", help="Optional path to write cache JSON.")
    compute_parser.add_argument("files", nargs="+", help="Input files to hash.")
    compute_parser.set_defaults(func=_cmd_compute)

    check_parser = subparsers.add_parser("check", help="Check files against cache JSON.")
    check_parser.add_argument("--cache", required=True, help="Path to cache JSON.")
    check_parser.add_argument("files", nargs="+", help="Input files to verify.")
    check_parser.set_defaults(func=_cmd_check)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
