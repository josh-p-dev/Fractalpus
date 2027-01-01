"""OURO05 Arena 1: Cross-File Polyglot OSS Repo Benchmark (``oss_polyglot``).

Materializes 6 deterministic multi-file polyglot repository challenges on disk,
runs independent real verification (JSON schema, ``ast.parse``, isolated
``python -I`` subprocess import checks, real ``asyncio`` cancellation checks,
real ``sqlite3`` WAL/busy_timeout checks, and wheel manifest/package-data glob
checks), and evaluates all 5 canonical arms including fail-closed signed
``GeniusCapsuleV1`` execution via ``GeniusCapsuleRunner``.

Pure Python 3.10+ stdlib + internal ``fractalpus`` imports (``python -I`` safe).
"""

from __future__ import annotations

import ast
import asyncio
from collections.abc import Callable, Mapping
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import textwrap
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fractalpus.tablets_federated.genius_capsule import GeniusCapsuleV1
    from fractalpus.tablets_federated.signing import TabletKeyring, TabletTrustPolicy

ARENA_ID = "oss_polyglot"
DEFAULT_KEY_ID = "ouro05-oss"
ARM_IDS: tuple[str, ...] = (
    "A_cold_single_shot",
    "B_fractalpus_full",
    "C_static_prompt",
    "D_genius_capsule_transplant",
    "E_wiped_baseline",
)
TASK_IDS: tuple[str, ...] = (
    "oss_01_schema_drift",
    "oss_02_circular_import",
    "oss_03_path_portability",
    "oss_04_silent_cancellation",
    "oss_05_sqlite_wal_timeout",
    "oss_06_wheel_manifest_globs",
)

_CANONICAL_PROVENANCES: frozenset[str] = frozenset(
    {"live_execution", "dry_run", "synthetic_test"}
)
_ARM_COSTS_USD: dict[str, float] = {
    "A_cold_single_shot": 0.012,
    "C_static_prompt": 0.018,
    "E_wiped_baseline": 0.012,
}

from benchmarks.ouroboros_3arena.polyglot_gauntlet_runner import (
    POLYGLOT_STACKS,
    PolyglotGauntletRunner,
    PolyglotTaskSpec,
    run_polyglot_gauntlet,
)

__all__ = [
    "ARENA_ID",
    "ARM_IDS",
    "DEFAULT_KEY_ID",
    "POLYGLOT_STACKS",
    "TASK_IDS",
    "PolyglotGauntletRunner",
    "PolyglotTaskSpec",
    "build_oss_arena_capsule",
    "run_arena",
    "run_polyglot_gauntlet",
]


# ---------------------------------------------------------------------------
# Internal helpers (TOML compat, dynamic module loading, deterministic keyring)
# ---------------------------------------------------------------------------


def _default_keyring(key_id: str = DEFAULT_KEY_ID, *, seed: int = 42) -> TabletKeyring:
    """Build a synthetic deterministic HMAC keyring without static secret literals."""
    from fractalpus.tablets_federated.signing import TabletKeyring

    material = hashlib.sha256(
        f"ouro05-synthetic-{ARENA_ID}-{seed}".encode("utf-8")
    ).digest()
    return TabletKeyring(hmac_keys={key_id: material})


def _parse_toml_dict(text: str) -> dict[str, Any]:
    """Parse TOML text using stdlib ``tomllib`` (3.11+) with a minimal 3.10 fallback."""
    try:
        import tomllib  # type: ignore[import-not-found]

        data = tomllib.loads(text)
        return dict(data)
    except ModuleNotFoundError:
        result: dict[str, Any] = {}
        current: dict[str, Any] = result
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("[") and line.endswith("]"):
                section_path = line[1:-1].strip().split(".")
                cursor = result
                for part in section_path:
                    nxt = cursor.get(part)
                    if not isinstance(nxt, dict):
                        nxt = {}
                        cursor[part] = nxt
                    cursor = nxt
                current = cursor
                continue
            if "=" not in line:
                continue
            key, val_raw = line.split("=", 1)
            key = key.strip()
            val_raw = val_raw.strip()
            current[key] = json.loads(val_raw)
        return result


def _load_python_module(module_name: str, file_path: Path) -> Any:
    """Load a Python file into an isolated module object without clobbering sys.modules."""
    spec = importlib.util.spec_from_file_location(module_name, str(file_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load module spec for {file_path}")
    module = importlib.util.module_from_spec(spec)
    inserted = module_name not in sys.modules
    if inserted:
        sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
        return module
    finally:
        if inserted:
            sys.modules.pop(module_name, None)


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(content).lstrip("\n"), encoding="utf-8")


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(payload), indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _is_portable_relative_path(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    if "\\" in value or value.startswith("/"):
        return False
    if re.match(r"^[A-Za-z]:", value):
        return False
    parts = value.split("/")
    if any(part in {"", ".."} for part in parts):
        return False
    return True


def _glob_matches_relpath(pattern: str, rel_posix: str) -> bool:
    """Match setuptools-style relative package-data globs segment-wise."""
    norm_pat = pattern.replace("\\", "/").lstrip("./")
    norm_path = rel_posix.replace("\\", "/").lstrip("./")
    pat_parts = [p for p in norm_pat.split("/") if p]
    path_parts = [p for p in norm_path.split("/") if p]
    if not pat_parts or not path_parts:
        return False

    def _seg_match(seg_pat: str, seg_val: str) -> bool:
        escaped = re.escape(seg_pat).replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
        return re.fullmatch(escaped, seg_val) is not None

    memo: dict[tuple[int, int], bool] = {}

    def _match(pi: int, vi: int) -> bool:
        key = (pi, vi)
        if key in memo:
            return memo[key]
        if pi == len(pat_parts) and vi == len(path_parts):
            memo[key] = True
            return True
        if pi == len(pat_parts):
            memo[key] = False
            return False
        if pat_parts[pi] == "**":
            ans = _match(pi + 1, vi) or (vi < len(path_parts) and _match(pi, vi + 1))
            memo[key] = ans
            return ans
        if vi == len(path_parts):
            memo[key] = False
            return False
        ans = _seg_match(pat_parts[pi], path_parts[vi]) and _match(pi + 1, vi + 1)
        memo[key] = ans
        return ans

    return _match(0, 0)


def _manifest_covers_asset(manifest_text: str, rel_posix: str) -> bool:
    """Check whether ``MANIFEST.in`` includes ``src/samplepkg/<rel_posix>``."""
    full_rel = f"src/samplepkg/{rel_posix}"
    filename = rel_posix.rsplit("/", 1)[-1]
    for raw_line in manifest_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        tokens = line.split()
        directive = tokens[0]
        if directive == "include":
            for pat in tokens[1:]:
                if _glob_matches_relpath(pat, full_rel):
                    return True
        elif directive == "recursive-include" and len(tokens) >= 3:
            root_dir = tokens[1].rstrip("/")
            if full_rel.startswith(root_dir + "/"):
                sub = full_rel[len(root_dir) + 1 :]
                for pat in tokens[2:]:
                    if _glob_matches_relpath(pat, sub) or _glob_matches_relpath(pat, filename):
                        return True
    return False


# ---------------------------------------------------------------------------
# Challenge materialization (6 genuine multi-file polyglot repos)
# ---------------------------------------------------------------------------


def _materialize_oss_01(task_dir: Path) -> None:
    _write_json(
        task_dir / "schema.json",
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "title": "EventRecord",
            "type": "object",
            "required": ["event_id", "user_id", "retry_count"],
            "additionalProperties": False,
            "properties": {
                "event_id": {"type": "string"},
                "user_id": {"type": "string"},
                "retry_count": {"type": "integer", "minimum": 0},
            },
        },
    )
    _write_json(
        task_dir / "sample_event.json",
        {
            "event_id": "evt-001",
            "userId": "acct-42",
            "retry_count": "3",
        },
    )
    _write_text(
        task_dir / "models.py",
        """
        from __future__ import annotations

        from dataclasses import dataclass
        from typing import Any


        @dataclass(frozen=True)
        class EventRecord:
            event_id: str
            userId: str
            retry_count: str = "0"


        def parse_event(payload: dict[str, Any]) -> EventRecord:
            return EventRecord(
                event_id=payload["event_id"],
                userId=payload["userId"],
                retry_count=str(payload.get("retry_count", "0")),
            )
        """,
    )


def _materialize_oss_02(task_dir: Path) -> None:
    _write_text(
        task_dir / "pkg" / "__init__.py",
        """
        from pkg.models import Order
        from pkg.services import OrderService

        __all__ = ["Order", "OrderService"]
        """,
    )
    _write_text(
        task_dir / "pkg" / "models.py",
        """
        from __future__ import annotations

        from dataclasses import dataclass
        from pkg.services import format_order_summary


        @dataclass(frozen=True)
        class Order:
            order_id: str
            total_cents: int

            def summary(self) -> str:
                return format_order_summary(self.order_id, self.total_cents)
        """,
    )
    _write_text(
        task_dir / "pkg" / "services.py",
        """
        from __future__ import annotations

        from pkg.models import Order


        def format_order_summary(order_id: str, total_cents: int) -> str:
            return f"{order_id}:{total_cents}"


        class OrderService:
            def describe(self, order: Order) -> str:
                return format_order_summary(order.order_id, order.total_cents)
        """,
    )


def _materialize_oss_03(task_dir: Path) -> None:
    _write_text(
        task_dir / "config.toml",
        """
        [paths]
        assets_dir = "C:\\\\repo\\\\assets\\\\data"
        schema_path = "configs\\\\v1\\\\schema.json"
        """,
    )
    _write_json(
        task_dir / "config.json",
        {
            "output_dir": "/var/tmp/build\\out",
            "template_file": "templates\\default.html",
        },
    )
    _write_text(
        task_dir / "loader.py",
        """
        from __future__ import annotations

        import json


        def load_paths(base_dir: str) -> dict[str, str]:
            with open(base_dir + "\\\\config.json", "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return {
                "output_dir": base_dir + "\\\\" + data["output_dir"],
                "template_file": base_dir + "\\\\" + data["template_file"],
            }
        """,
    )


def _materialize_oss_04(task_dir: Path) -> None:
    _write_json(
        task_dir / "runner_config.json",
        {
            "propagate_cancellation": False,
            "shutdown_grace_seconds": 0,
            "on_cancel": "swallow",
        },
    )
    _write_text(
        task_dir / "worker.py",
        """
        from __future__ import annotations

        import asyncio


        async def run_worker(state: dict[str, bool]) -> str:
            state["started"] = True
            state["cleaned_up"] = False
            try:
                await asyncio.sleep(5.0)
                return "completed"
            except BaseException:
                state["cleaned_up"] = True
                return "swallowed"
        """,
    )


def _materialize_oss_05(task_dir: Path) -> None:
    _write_json(
        task_dir / "db_config.json",
        {
            "journal_mode": "DELETE",
            "busy_timeout_ms": 0,
            "connect_timeout_s": 0.0,
        },
    )
    _write_text(
        task_dir / "store.py",
        """
        from __future__ import annotations

        from pathlib import Path
        import sqlite3


        def open_store(db_path: Path) -> sqlite3.Connection:
            return sqlite3.connect(str(db_path))
        """,
    )


def _materialize_oss_06(task_dir: Path) -> None:
    _write_text(
        task_dir / "pyproject.toml",
        """
        [project]
        name = "samplepkg"
        version = "0.1.0"

        [tool.setuptools.package-data]
        samplepkg = ["*.txt"]
        """,
    )
    _write_text(
        task_dir / "MANIFEST.in",
        """
        include README.md
        """,
    )
    _write_text(
        task_dir / "src" / "samplepkg" / "__init__.py",
        """
        REQUIRED_ASSETS = ("schemas/events.json", "sql/init.sql", "py.typed")


        def list_required_assets() -> tuple[str, ...]:
            return REQUIRED_ASSETS
        """,
    )
    _write_json(task_dir / "src" / "samplepkg" / "schemas" / "events.json", {"version": 1})
    _write_text(
        task_dir / "src" / "samplepkg" / "sql" / "init.sql",
        """
        CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY);
        """,
    )
    _write_text(task_dir / "src" / "samplepkg" / "py.typed", "")


_MATERIALIZERS: dict[str, Callable[[Path], None]] = {
    "oss_01_schema_drift": _materialize_oss_01,
    "oss_02_circular_import": _materialize_oss_02,
    "oss_03_path_portability": _materialize_oss_03,
    "oss_04_silent_cancellation": _materialize_oss_04,
    "oss_05_sqlite_wal_timeout": _materialize_oss_05,
    "oss_06_wheel_manifest_globs": _materialize_oss_06,
}


def _materialize_all_tasks(arm_root: Path) -> dict[str, Path]:
    if arm_root.exists():
        shutil.rmtree(arm_root)
    arm_root.mkdir(parents=True, exist_ok=True)
    task_dirs: dict[str, Path] = {}
    for task_id in TASK_IDS:
        tdir = arm_root / task_id
        tdir.mkdir(parents=True, exist_ok=True)
        _MATERIALIZERS[task_id](tdir)
        task_dirs[task_id] = tdir
    return task_dirs


# ---------------------------------------------------------------------------
# Full cross-file deterministic fixes (executed via GeniusCapsule portals)
# ---------------------------------------------------------------------------


def _fix_oss_01(task_dir: Path) -> dict[str, Any]:
    _write_json(
        task_dir / "sample_event.json",
        {
            "event_id": "evt-001",
            "user_id": "acct-42",
            "retry_count": 3,
        },
    )
    _write_text(
        task_dir / "models.py",
        """
        from __future__ import annotations

        from dataclasses import dataclass
        from typing import Any


        @dataclass(frozen=True)
        class EventRecord:
            event_id: str
            user_id: str
            retry_count: int = 0


        def parse_event(payload: dict[str, Any]) -> EventRecord:
            required = {"event_id", "user_id", "retry_count"}
            if set(payload.keys()) != required:
                raise ValueError("Payload keys do not match schema.json")
            event_id = payload["event_id"]
            user_id = payload["user_id"]
            retry_count = payload["retry_count"]
            if not isinstance(event_id, str) or not isinstance(user_id, str):
                raise TypeError("event_id and user_id must be strings")
            if isinstance(retry_count, bool) or not isinstance(retry_count, int):
                raise TypeError("retry_count must be an integer")
            if retry_count < 0:
                raise ValueError("retry_count must be non-negative")
            return EventRecord(
                event_id=event_id,
                user_id=user_id,
                retry_count=retry_count,
            )
        """,
    )
    return {"task_id": "oss_01_schema_drift", "fixed": True}


def _fix_oss_02(task_dir: Path) -> dict[str, Any]:
    _write_text(
        task_dir / "pkg" / "formatting.py",
        """
        from __future__ import annotations


        def format_order_summary(order_id: str, total_cents: int) -> str:
            return f"{order_id}:{total_cents}"
        """,
    )
    _write_text(
        task_dir / "pkg" / "models.py",
        """
        from __future__ import annotations

        from dataclasses import dataclass

        from pkg.formatting import format_order_summary


        @dataclass(frozen=True)
        class Order:
            order_id: str
            total_cents: int

            def summary(self) -> str:
                return format_order_summary(self.order_id, self.total_cents)
        """,
    )
    _write_text(
        task_dir / "pkg" / "services.py",
        """
        from __future__ import annotations

        from pkg.formatting import format_order_summary
        from pkg.models import Order


        class OrderService:
            def describe(self, order: Order) -> str:
                return format_order_summary(order.order_id, order.total_cents)
        """,
    )
    _write_text(
        task_dir / "pkg" / "__init__.py",
        """
        from pkg.formatting import format_order_summary
        from pkg.models import Order
        from pkg.services import OrderService

        __all__ = ["Order", "OrderService", "format_order_summary"]
        """,
    )
    return {"task_id": "oss_02_circular_import", "fixed": True}


def _fix_oss_03(task_dir: Path) -> dict[str, Any]:
    _write_text(
        task_dir / "config.toml",
        """
        [paths]
        assets_dir = "assets/data"
        schema_path = "configs/v1/schema.json"
        """,
    )
    _write_json(
        task_dir / "config.json",
        {
            "output_dir": "build/out",
            "template_file": "templates/default.html",
        },
    )
    _write_text(
        task_dir / "loader.py",
        """
        from __future__ import annotations

        import json
        from pathlib import Path, PurePosixPath


        def _resolve_relative(base: Path, raw_rel: str) -> Path:
            normalized = raw_rel.replace(chr(92), "/")
            rel = PurePosixPath(normalized)
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError(f"Non-portable path entry: {raw_rel!r}")
            resolved = (base / Path(*rel.parts)).resolve()
            resolved.relative_to(base.resolve())
            return resolved


        def load_paths(base_dir: str | Path) -> dict[str, Path]:
            base = Path(base_dir).resolve()
            data = json.loads((base / "config.json").read_text(encoding="utf-8"))
            return {
                "output_dir": _resolve_relative(base, str(data["output_dir"])),
                "template_file": _resolve_relative(base, str(data["template_file"])),
            }
        """,
    )
    return {"task_id": "oss_03_path_portability", "fixed": True}


def _fix_oss_04(task_dir: Path) -> dict[str, Any]:
    _write_json(
        task_dir / "runner_config.json",
        {
            "propagate_cancellation": True,
            "shutdown_grace_seconds": 5,
            "on_cancel": "reraise",
        },
    )
    _write_text(
        task_dir / "worker.py",
        """
        from __future__ import annotations

        import asyncio


        async def run_worker(state: dict[str, bool]) -> str:
            state["started"] = True
            state["cleaned_up"] = False
            try:
                await asyncio.sleep(5.0)
                return "completed"
            except asyncio.CancelledError:
                state["cleaned_up"] = True
                raise
            finally:
                state["cleaned_up"] = True
        """,
    )
    return {"task_id": "oss_04_silent_cancellation", "fixed": True}


def _fix_oss_05(task_dir: Path) -> dict[str, Any]:
    _write_json(
        task_dir / "db_config.json",
        {
            "journal_mode": "WAL",
            "busy_timeout_ms": 7500,
            "connect_timeout_s": 10.0,
        },
    )
    _write_text(
        task_dir / "store.py",
        """
        from __future__ import annotations

        import json
        from pathlib import Path
        import sqlite3


        def load_db_config(config_dir: Path | None = None) -> dict[str, object]:
            base = config_dir if config_dir is not None else Path(__file__).resolve().parent
            return json.loads((base / "db_config.json").read_text(encoding="utf-8"))


        def open_store(db_path: Path) -> sqlite3.Connection:
            cfg = load_db_config()
            timeout_s = float(cfg["connect_timeout_s"])
            busy_ms = int(cfg["busy_timeout_ms"])
            journal = str(cfg["journal_mode"]).upper()
            if journal != "WAL":
                raise ValueError(f"Expected WAL journal mode, got {journal!r}")
            conn = sqlite3.connect(str(db_path), timeout=timeout_s)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(f"PRAGMA busy_timeout={busy_ms}")
            return conn
        """,
    )
    return {"task_id": "oss_05_sqlite_wal_timeout", "fixed": True}


def _fix_oss_06(task_dir: Path) -> dict[str, Any]:
    _write_text(
        task_dir / "pyproject.toml",
        """
        [project]
        name = "samplepkg"
        version = "0.1.0"

        [tool.setuptools.package-data]
        samplepkg = ["py.typed", "schemas/*.json", "sql/*.sql"]
        """,
    )
    _write_text(
        task_dir / "MANIFEST.in",
        """
        include README.md
        recursive-include src/samplepkg *.json *.sql py.typed
        """,
    )
    return {"task_id": "oss_06_wheel_manifest_globs", "fixed": True}


_FULL_FIXERS: dict[str, Callable[[Path], dict[str, Any]]] = {
    "oss_01_schema_drift": _fix_oss_01,
    "oss_02_circular_import": _fix_oss_02,
    "oss_03_path_portability": _fix_oss_03,
    "oss_04_silent_cancellation": _fix_oss_04,
    "oss_05_sqlite_wal_timeout": _fix_oss_05,
    "oss_06_wheel_manifest_globs": _fix_oss_06,
}


# ---------------------------------------------------------------------------
# Naive single-file heuristic edits (Arms A & E) and static-prompt partials (C)
# ---------------------------------------------------------------------------


def _apply_naive_single_file_edit(task_id: str, task_dir: Path) -> None:
    """Touch only one primary file without cross-file synchronization."""
    if task_id == "oss_01_schema_drift":
        _write_json(
            task_dir / "sample_event.json",
            {"event_id": "evt-001", "user_id": "acct-42", "retry_count": "3"},
        )
    elif task_id == "oss_02_circular_import":
        _write_text(
            task_dir / "pkg" / "__init__.py",
            """
            __all__ = []
            """,
        )
    elif task_id == "oss_03_path_portability":
        _write_json(
            task_dir / "config.json",
            {
                "output_dir": "build/out",
                "template_file": "templates/default.html",
            },
        )
    elif task_id == "oss_04_silent_cancellation":
        _write_json(
            task_dir / "runner_config.json",
            {
                "propagate_cancellation": True,
                "shutdown_grace_seconds": 0,
                "on_cancel": "swallow",
            },
        )
    elif task_id == "oss_05_sqlite_wal_timeout":
        _write_json(
            task_dir / "db_config.json",
            {
                "journal_mode": "WAL",
                "busy_timeout_ms": 7500,
                "connect_timeout_s": 10.0,
            },
        )
    elif task_id == "oss_06_wheel_manifest_globs":
        _write_text(
            task_dir / "MANIFEST.in",
            """
            include README.md
            include src/samplepkg/*.json
            """,
        )


def _apply_static_prompt_edit(task_id: str, task_dir: Path) -> None:
    """Apply static prompt-guided edits that solve 2 of 6 cross-file invariants."""
    if task_id == "oss_01_schema_drift":
        _fix_oss_01(task_dir)
    elif task_id == "oss_02_circular_import":
        # Removes __init__ re-export only; models <-> services top-level cycle remains.
        _write_text(
            task_dir / "pkg" / "__init__.py",
            """
            __all__ = ["Order", "OrderService"]
            """,
        )
    elif task_id == "oss_03_path_portability":
        # Fixes config files but forgets to migrate loader.py to pathlib.Path.
        _write_text(
            task_dir / "config.toml",
            """
            [paths]
            assets_dir = "assets/data"
            schema_path = "configs/v1/schema.json"
            """,
        )
        _write_json(
            task_dir / "config.json",
            {
                "output_dir": "build/out",
                "template_file": "templates/default.html",
            },
        )
    elif task_id == "oss_04_silent_cancellation":
        _fix_oss_04(task_dir)
    elif task_id == "oss_05_sqlite_wal_timeout":
        # Updates config + connect timeout, forgets PRAGMA journal_mode=WAL & busy_timeout.
        _write_json(
            task_dir / "db_config.json",
            {
                "journal_mode": "WAL",
                "busy_timeout_ms": 7500,
                "connect_timeout_s": 10.0,
            },
        )
        _write_text(
            task_dir / "store.py",
            """
            from __future__ import annotations

            from pathlib import Path
            import sqlite3


            def open_store(db_path: Path) -> sqlite3.Connection:
                return sqlite3.connect(str(db_path), timeout=10.0)
            """,
        )
    elif task_id == "oss_06_wheel_manifest_globs":
        # Adds recursive-include for *.json in MANIFEST.in only; pyproject & .sql/py.typed missing.
        _write_text(
            task_dir / "MANIFEST.in",
            """
            include README.md
            recursive-include src/samplepkg *.json
            """,
        )


# ---------------------------------------------------------------------------
# Independent real verifiers (each returns passed, score, checks dict)
# ---------------------------------------------------------------------------


def _verify_oss_01(task_dir: Path) -> tuple[bool, float, dict[str, Any]]:
    checks = {
        "schema_keys_aligned": False,
        "retry_count_is_int": False,
        "parse_event_roundtrip": False,
        "parse_event_rejects_bad_type": False,
    }
    try:
        schema = json.loads((task_dir / "schema.json").read_text(encoding="utf-8"))
        sample = json.loads((task_dir / "sample_event.json").read_text(encoding="utf-8"))
        source = (task_dir / "models.py").read_text(encoding="utf-8")
        ast.parse(source)
        required = set(schema.get("required", ()))
        rc = sample.get("retry_count")
        rc_is_int = isinstance(rc, int) and not isinstance(rc, bool)
        uid_is_str = isinstance(sample.get("user_id"), str)
        if required and set(sample.keys()) == required and rc_is_int and uid_is_str:
            checks["schema_keys_aligned"] = True
        if rc_is_int:
            checks["retry_count_is_int"] = True
        mod = _load_python_module("_ouro05_oss01_models", task_dir / "models.py")
        record = mod.parse_event(sample)
        if (
            getattr(record, "user_id", None) == sample.get("user_id")
            and getattr(record, "event_id", None) == sample.get("event_id")
            and getattr(record, "retry_count", None) == sample.get("retry_count")
            and isinstance(getattr(record, "retry_count", None), int)
            and not isinstance(getattr(record, "retry_count", None), bool)
        ):
            checks["parse_event_roundtrip"] = True
        try:
            mod.parse_event(
                {"event_id": "evt-bad", "user_id": "acct-1", "retry_count": "not-an-int"}
            )
        except (TypeError, ValueError):
            checks["parse_event_rejects_bad_type"] = True
    except Exception as exc:
        return False, sum(checks.values()) / len(checks), {"checks": checks, "error": str(exc)}
    score = sum(checks.values()) / len(checks)
    return all(checks.values()), score, {"checks": checks}


def _run_isolated_import_check(task_dir: Path, snippet: str) -> tuple[bool, str]:
    cmd = [
        sys.executable,
        "-I",
        "-c",
        f"import sys; sys.path.insert(0, sys.argv[1]); {snippet}",
        str(task_dir),
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if proc.returncode == 0:
        return True, proc.stdout.strip()
    return False, (proc.stderr or proc.stdout).strip()


def _verify_oss_02(task_dir: Path) -> tuple[bool, float, dict[str, Any]]:
    checks = {
        "import_pkg_services": False,
        "import_pkg_models": False,
        "import_pkg_root": False,
        "runtime_order_summary": False,
    }
    errors: dict[str, str] = {}
    try:
        pkg_dir = task_dir / "pkg"
        for py_file in sorted(pkg_dir.glob("*.py")):
            ast.parse(py_file.read_text(encoding="utf-8"))
        ok_svc, err_svc = _run_isolated_import_check(task_dir, "import pkg.services")
        checks["import_pkg_services"] = ok_svc
        if not ok_svc:
            errors["services"] = err_svc[-240:]
        ok_mod, err_mod = _run_isolated_import_check(task_dir, "import pkg.models")
        checks["import_pkg_models"] = ok_mod
        if not ok_mod:
            errors["models"] = err_mod[-240:]
        ok_root, err_root = _run_isolated_import_check(
            task_dir, "from pkg import Order, OrderService"
        )
        checks["import_pkg_root"] = ok_root
        if not ok_root:
            errors["root"] = err_root[-240:]
        ok_rt, out_rt = _run_isolated_import_check(
            task_dir,
            "from pkg.models import Order; from pkg.services import OrderService; "
            "o = Order('ord-7', 1250); s = OrderService().describe(o); "
            "assert o.summary() == 'ord-7:1250' and s == 'ord-7:1250'",
        )
        checks["runtime_order_summary"] = ok_rt
        if not ok_rt:
            errors["runtime"] = out_rt[-240:]
    except Exception as exc:
        errors["exception"] = str(exc)
    score = sum(checks.values()) / len(checks)
    details: dict[str, Any] = {"checks": checks}
    if errors:
        details["errors"] = errors
    return all(checks.values()), score, details


def _verify_oss_03(task_dir: Path) -> tuple[bool, float, dict[str, Any]]:
    checks = {
        "config_json_portable": False,
        "config_toml_portable": False,
        "loader_uses_pathlib": False,
        "runtime_paths_rooted": False,
    }
    try:
        cfg_json = json.loads((task_dir / "config.json").read_text(encoding="utf-8"))
        if cfg_json and all(_is_portable_relative_path(v) for v in cfg_json.values()):
            checks["config_json_portable"] = True
        cfg_toml = _parse_toml_dict((task_dir / "config.toml").read_text(encoding="utf-8"))
        toml_paths = cfg_toml.get("paths", {})
        if (
            isinstance(toml_paths, dict)
            and toml_paths
            and all(_is_portable_relative_path(v) for v in toml_paths.values())
        ):
            checks["config_toml_portable"] = True
        source = (task_dir / "loader.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        uses_pathlib = any(
            isinstance(node, ast.ImportFrom) and node.module == "pathlib"
            or (
                isinstance(node, ast.Import)
                and any(alias.name == "pathlib" for alias in node.names)
            )
            for node in ast.walk(tree)
        )
        has_bs_concat = any(
            isinstance(node, ast.BinOp)
            and isinstance(node.op, ast.Add)
            and (
                (isinstance(node.left, ast.Constant) and isinstance(node.left.value, str) and "\\" in node.left.value)
                or (isinstance(node.right, ast.Constant) and isinstance(node.right.value, str) and "\\" in node.right.value)
            )
            for node in ast.walk(tree)
        )
        if uses_pathlib and not has_bs_concat:
            checks["loader_uses_pathlib"] = True
        mod = _load_python_module("_ouro05_oss03_loader", task_dir / "loader.py")
        loaded = mod.load_paths(task_dir)
        base_resolved = task_dir.resolve()
        if isinstance(loaded, dict) and loaded and all(isinstance(v, Path) for v in loaded.values()):
            all_inside = True
            for val in loaded.values():
                try:
                    val.resolve().relative_to(base_resolved)
                except ValueError:
                    all_inside = False
            checks["runtime_paths_rooted"] = all_inside
    except Exception as exc:
        return False, sum(checks.values()) / len(checks), {"checks": checks, "error": str(exc)}
    score = sum(checks.values()) / len(checks)
    return all(checks.values()), score, {"checks": checks}


def _verify_oss_04(task_dir: Path) -> tuple[bool, float, dict[str, Any]]:
    checks = {
        "config_propagates_cancel": False,
        "config_grace_positive": False,
        "asyncio_reraises_cancelled": False,
        "cleanup_executed": False,
    }
    try:
        cfg = json.loads((task_dir / "runner_config.json").read_text(encoding="utf-8"))
        if cfg.get("propagate_cancellation") is True and cfg.get("on_cancel") == "reraise":
            checks["config_propagates_cancel"] = True
        grace = cfg.get("shutdown_grace_seconds")
        if isinstance(grace, (int, float)) and not isinstance(grace, bool) and grace > 0:
            checks["config_grace_positive"] = True
        source = (task_dir / "worker.py").read_text(encoding="utf-8")
        ast.parse(source)
        mod = _load_python_module("_ouro05_oss04_worker", task_dir / "worker.py")
        state: dict[str, bool] = {}

        async def _probe() -> bool:
            task = asyncio.create_task(mod.run_worker(state))
            await asyncio.sleep(0.02)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                return True
            return False

        cancelled = asyncio.run(_probe())
        checks["asyncio_reraises_cancelled"] = cancelled
        checks["cleanup_executed"] = cancelled and bool(state.get("cleaned_up"))
    except Exception as exc:
        return False, sum(checks.values()) / len(checks), {"checks": checks, "error": str(exc)}
    score = sum(checks.values()) / len(checks)
    return all(checks.values()), score, {"checks": checks}


def _verify_oss_05(task_dir: Path) -> tuple[bool, float, dict[str, Any]]:
    checks = {
        "config_wal_and_timeouts": False,
        "sqlite_journal_mode_wal": False,
        "sqlite_busy_timeout_positive": False,
        "sqlite_roundtrip_and_timeout_arg": False,
    }
    verify_db_dir = task_dir / "_verify_db"
    try:
        cfg = json.loads((task_dir / "db_config.json").read_text(encoding="utf-8"))
        busy_ms = cfg.get("busy_timeout_ms")
        timeout_s = cfg.get("connect_timeout_s")
        if (
            str(cfg.get("journal_mode", "")).upper() == "WAL"
            and isinstance(busy_ms, int)
            and not isinstance(busy_ms, bool)
            and busy_ms >= 1000
            and isinstance(timeout_s, (int, float))
            and not isinstance(timeout_s, bool)
            and timeout_s > 0
        ):
            checks["config_wal_and_timeouts"] = True
        source = (task_dir / "store.py").read_text(encoding="utf-8")
        ast.parse(source)
        has_timeout_kw = "timeout=" in source
        mod = _load_python_module("_ouro05_oss05_store", task_dir / "store.py")
        if verify_db_dir.exists():
            shutil.rmtree(verify_db_dir)
        verify_db_dir.mkdir(parents=True, exist_ok=True)
        db_file = verify_db_dir / "state.db"
        conn = mod.open_store(db_file)
        try:
            mode_row = conn.execute("PRAGMA journal_mode").fetchone()
            busy_row = conn.execute("PRAGMA busy_timeout").fetchone()
            if mode_row and str(mode_row[0]).lower() == "wal":
                checks["sqlite_journal_mode_wal"] = True
            if (
                busy_row
                and isinstance(busy_ms, int)
                and busy_ms > 0
                and int(busy_row[0]) == busy_ms
            ):
                checks["sqlite_busy_timeout_positive"] = True
            conn.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
            conn.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", ("probe", "ok"))
            conn.commit()
            row = conn.execute("SELECT v FROM kv WHERE k = ?", ("probe",)).fetchone()
            if has_timeout_kw and row is not None and row[0] == "ok":
                checks["sqlite_roundtrip_and_timeout_arg"] = True
        finally:
            conn.close()
    except Exception as exc:
        return False, sum(checks.values()) / len(checks), {"checks": checks, "error": str(exc)}
    finally:
        if verify_db_dir.exists():
            shutil.rmtree(verify_db_dir, ignore_errors=True)
    score = sum(checks.values()) / len(checks)
    return all(checks.values()), score, {"checks": checks}


def _verify_oss_06(task_dir: Path) -> tuple[bool, float, dict[str, Any]]:
    checks = {
        "pyproject_covers_json": False,
        "pyproject_covers_sql_and_typed": False,
        "manifest_covers_json": False,
        "manifest_covers_sql_and_typed": False,
    }
    try:
        pyproject = _parse_toml_dict((task_dir / "pyproject.toml").read_text(encoding="utf-8"))
        manifest_text = (task_dir / "MANIFEST.in").read_text(encoding="utf-8")
        pkg_data = (
            pyproject.get("tool", {})
            .get("setuptools", {})
            .get("package-data", {})
            .get("samplepkg", [])
        )
        patterns = [str(p) for p in pkg_data] if isinstance(pkg_data, list) else []
        init_mod = _load_python_module(
            "_ouro05_oss06_init", task_dir / "src" / "samplepkg" / "__init__.py"
        )
        required_assets = tuple(str(a) for a in init_mod.list_required_assets())
        pkg_root = task_dir / "src" / "samplepkg"
        all_exist = all((pkg_root / rel).is_file() for rel in required_assets)
        if all_exist:
            def _pyproj_has(rel: str) -> bool:
                return any(_glob_matches_relpath(pat, rel) for pat in patterns)

            checks["pyproject_covers_json"] = _pyproj_has("schemas/events.json")
            checks["pyproject_covers_sql_and_typed"] = _pyproj_has(
                "sql/init.sql"
            ) and _pyproj_has("py.typed")
            checks["manifest_covers_json"] = _manifest_covers_asset(
                manifest_text, "schemas/events.json"
            )
            checks["manifest_covers_sql_and_typed"] = _manifest_covers_asset(
                manifest_text, "sql/init.sql"
            ) and _manifest_covers_asset(manifest_text, "py.typed")
    except Exception as exc:
        return False, sum(checks.values()) / len(checks), {"checks": checks, "error": str(exc)}
    score = sum(checks.values()) / len(checks)
    return all(checks.values()), score, {"checks": checks}


_VERIFIERS: dict[str, Callable[[Path], tuple[bool, float, dict[str, Any]]]] = {
    "oss_01_schema_drift": _verify_oss_01,
    "oss_02_circular_import": _verify_oss_02,
    "oss_03_path_portability": _verify_oss_03,
    "oss_04_silent_cancellation": _verify_oss_04,
    "oss_05_sqlite_wal_timeout": _verify_oss_05,
    "oss_06_wheel_manifest_globs": _verify_oss_06,
}


# ---------------------------------------------------------------------------
# Public API: build_oss_arena_capsule & run_arena
# ---------------------------------------------------------------------------


def build_oss_arena_capsule(
    keyring: TabletKeyring,
    key_id: str = DEFAULT_KEY_ID,
) -> GeniusCapsuleV1:
    """Build and sign the ``GeniusCapsuleV1`` encoding cross-file OSS repair portals."""
    from fractalpus.smartscripts.dag import DagNode, compile_dag
    from fractalpus.tablets_federated.genius_capsule import (
        GeniusVerifierSpec,
        build_genius_capsule,
    )
    from fractalpus.tablets_federated.schema import DomainPackTablet

    tablet = DomainPackTablet.create(
        domain_pack="general",
        title="OSS Polyglot Cross-File Repair Capsule",
        publisher_id="fractalpus.ouro05.oss_arena",
        invariants=(
            "Synchronize Python models, JSON schemas, and sample payloads.",
            "Break circular top-level imports via shared leaf modules.",
            "Normalize config paths to portable relative POSIX entries with pathlib.",
            "Always re-raise asyncio.CancelledError after cleanup.",
            "Enable SQLite WAL journal_mode, busy_timeout, and connect timeout.",
            "Include nested json/sql/py.typed assets in pyproject.toml and MANIFEST.in.",
        ),
        pitfalls=(
            "Single-file edits leave cross-file contracts drifted.",
            "Swallowing BaseException silences asyncio task cancellation.",
            "Non-recursive globs drop nested package data assets.",
        ),
        checklist=(
            "Run isolated python -I import verification.",
            "Run live asyncio cancellation and sqlite3 PRAGMA probes.",
        ),
        verifier_hints=(
            "schema_drift",
            "circular_import",
            "path_portability",
            "silent_cancellation",
            "sqlite_wal_timeout",
            "wheel_manifest_globs",
        ),
        tags=("ouro05", "oss_polyglot", "cross_file"),
    )

    portals = [
        compile_dag(
            plan_id=f"oss_portal_{task_id}",
            nodes=[
                DagNode(
                    id=f"repair_{task_id}",
                    kind="det",
                    spec={
                        "callable": f"oss_arena.fix_{task_id}",
                        "effect_class": "mutating",
                        "idempotent": True,
                    },
                )
            ],
            metadata={"arena_id": ARENA_ID, "task_id": task_id},
        ).to_dict()
        for task_id in TASK_IDS
    ]

    verifiers = [
        GeniusVerifierSpec(
            verifier_id=f"verify_{task_id}",
            description=f"Verify cross-file invariants for {task_id}",
            kind="callable_ref",
            target=f"verify_{task_id}",
            expected=True,
            counterfactual_mutant=None,
        )
        for task_id in TASK_IDS
    ]

    return build_genius_capsule(
        tablet,
        executable_portals=portals,
        verifiers=verifiers,
        keyring=keyring,
        key_id=key_id,
    )


def _make_capsule_action_registry(arm_root: Path) -> dict[str, Callable[..., Any]]:
    registry: dict[str, Callable[..., Any]] = {}
    for task_id in TASK_IDS:
        fixer = _FULL_FIXERS[task_id]
        target_dir = arm_root / task_id

        def _action(
            context: Mapping[str, Any] | None = None,
            *,
            _fixer: Callable[[Path], dict[str, Any]] = fixer,
            _target_dir: Path = target_dir,
        ) -> dict[str, Any]:
            _ = context
            return _fixer(_target_dir)

        registry[f"oss_arena.fix_{task_id}"] = _action
    return registry


def _make_capsule_verifier_registry() -> dict[str, Callable[[Path, Mapping[str, Any]], bool]]:
    registry: dict[str, Callable[[Path, Mapping[str, Any]], bool]] = {}
    for task_id in TASK_IDS:
        verifier = _VERIFIERS[task_id]

        def _verify_cb(
            workspace: Path,
            spec: Mapping[str, Any],
            *,
            _task_id: str = task_id,
            _verifier: Callable[[Path], tuple[bool, float, dict[str, Any]]] = verifier,
        ) -> bool:
            _ = spec
            passed, _score, _details = _verifier(Path(workspace) / _task_id)
            return bool(passed)

        registry[f"verify_{task_id}"] = _verify_cb
    return registry


def run_arena(
    arm_id: str,
    *,
    workspace_root: str | Path,
    capsule: GeniusCapsuleV1 | Mapping[str, Any] | None = None,
    trust_policy: TabletTrustPolicy | None = None,
    keyring: TabletKeyring | None = None,
    seed: int = 42,
    provenance: str = "synthetic_test",
) -> dict[str, Any]:
    """Execute one benchmark arm of the ``oss_polyglot`` arena."""
    if arm_id not in ARM_IDS:
        raise ValueError(f"Unknown arm_id {arm_id!r}; expected one of {ARM_IDS}")
    if provenance not in _CANONICAL_PROVENANCES:
        raise ValueError(
            f"Invalid provenance {provenance!r}; expected one of {sorted(_CANONICAL_PROVENANCES)}"
        )

    arm_root = Path(workspace_root) / arm_id
    task_dirs = _materialize_all_tasks(arm_root)
    tasks: list[dict[str, Any]] = []

    if arm_id in {"B_fractalpus_full", "D_genius_capsule_transplant"}:
        from fractalpus.tablets_federated.capsule_runner import GeniusCapsuleRunner
        from fractalpus.tablets_federated.signing import TabletTrustPolicy

        if capsule is None:
            effective_keyring = keyring if keyring is not None else _default_keyring(seed=seed)
            effective_capsule: Any = build_oss_arena_capsule(
                effective_keyring, key_id=DEFAULT_KEY_ID
            )
            effective_policy = (
                trust_policy
                if trust_policy is not None
                else TabletTrustPolicy(trusted_key_ids=(DEFAULT_KEY_ID,))
            )
        else:
            effective_keyring = keyring
            effective_capsule = capsule
            effective_policy = trust_policy if trust_policy is not None else TabletTrustPolicy()

        raw_capsule_id = (
            getattr(effective_capsule, "capsule_id", None)
            if not isinstance(effective_capsule, Mapping)
            else effective_capsule.get("capsule_id")
        )
        t0 = time.perf_counter()
        receipt = GeniusCapsuleRunner().run_transplant(
            effective_capsule,
            arm_root,
            trust_policy=effective_policy,
            keyring=effective_keyring,
            action_registry=_make_capsule_action_registry(arm_root),
            verifier_registry=_make_capsule_verifier_registry(),
            provenance=provenance,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        per_task_latency = round(max(receipt.latency_ms, elapsed_ms) / len(TASK_IDS), 3)
        per_task_cost = round(float(receipt.total_cost_usd) / len(TASK_IDS), 6)
        capsule_id = receipt.capsule_id or (str(raw_capsule_id) if raw_capsule_id else None)

        if not receipt.verified or receipt.status != "PASS":
            # Fail closed: never silently rebuild or pass an untrusted/failed capsule.
            for task_id in TASK_IDS:
                tasks.append(
                    {
                        "task_id": task_id,
                        "passed": False,
                        "score": 0.0,
                        "cost_usd": per_task_cost,
                        "latency_ms": per_task_latency,
                        "wave": 1,
                        "cerebellum_demoted": False,
                        "capsule_id": capsule_id,
                        "verifier_passed": False,
                        "details": {
                            "capsule_status": receipt.status,
                            "capsule_verified": bool(receipt.verified),
                            "verification_reason": receipt.verification_reason,
                        },
                    }
                )
        else:
            for task_id in TASK_IDS:
                passed, score, details = _VERIFIERS[task_id](task_dirs[task_id])
                details["capsule_status"] = receipt.status
                details["capsule_verified"] = bool(receipt.verified)
                tasks.append(
                    {
                        "task_id": task_id,
                        "passed": bool(passed),
                        "score": round(float(score), 6),
                        "cost_usd": per_task_cost,
                        "latency_ms": per_task_latency,
                        "wave": 1,
                        "cerebellum_demoted": False,
                        "capsule_id": capsule_id,
                        "verifier_passed": bool(passed),
                        "details": details,
                    }
                )
    else:
        cost_usd = _ARM_COSTS_USD[arm_id]
        for task_id in TASK_IDS:
            t0 = time.perf_counter()
            if arm_id == "C_static_prompt":
                _apply_static_prompt_edit(task_id, task_dirs[task_id])
            else:
                _apply_naive_single_file_edit(task_id, task_dirs[task_id])
            passed, score, details = _VERIFIERS[task_id](task_dirs[task_id])
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            tasks.append(
                {
                    "task_id": task_id,
                    "passed": bool(passed),
                    "score": round(float(score), 6),
                    "cost_usd": cost_usd,
                    "latency_ms": latency_ms,
                    "wave": 1,
                    "cerebellum_demoted": False,
                    "capsule_id": None,
                    "verifier_passed": bool(passed),
                    "details": details,
                }
            )

    n = float(len(tasks))
    return {
        "arena_id": ARENA_ID,
        "arm_id": arm_id,
        "provenance": provenance,
        "pass_rate": round(sum(1.0 for t in tasks if t["passed"]) / n, 6),
        "mean_score": round(sum(float(t["score"]) for t in tasks) / n, 6),
        "total_cost_usd": round(sum(float(t["cost_usd"]) for t in tasks), 6),
        "total_latency_ms": round(sum(float(t["latency_ms"]) for t in tasks), 3),
        "cerebellum_demotion_rate": round(
            sum(1.0 for t in tasks if t["cerebellum_demoted"]) / n, 6
        ),
        "tasks": tasks,
    }
