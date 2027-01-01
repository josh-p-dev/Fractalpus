"""Pure-stdlib <20ms SessionStart non-blocking trigger for opt-in auto-upgrade.

Strictly ``python -I -S -B`` safe:
- Zero ``fractalpus.*`` imports
- Zero synchronous network calls
- Reads config + cached ``auto_upgrade_state.json`` in <5ms
- Emits 1-line notice once after a completed background upgrade
- Spawns a detached silent background process when enabled and cache is stale
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

STATE_FILENAME = "auto_upgrade_state.json"
ACK_FILENAME = "auto_upgrade_ack.json"
LOCK_FILENAME = "auto_upgrade.lock"
_WIN32_CREATE_NO_WINDOW = 0x08000000
_WIN32_DETACHED_PROCESS = 0x00000008
_SEMVER_RE = re.compile(r"^[vV]?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        os.replace(str(tmp_path), str(path))
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _parse_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _apply_cfg_overlay(cfg: dict[str, Any], raw: dict[str, Any]) -> None:
    if "enabled" in raw:
        cfg["enabled"] = raw["enabled"] if isinstance(raw["enabled"], bool) else False
    if "allow_major" in raw:
        cfg["allow_major"] = raw["allow_major"] if isinstance(raw["allow_major"], bool) else False
    if "notify_on_upgrade" in raw and isinstance(raw["notify_on_upgrade"], bool):
        cfg["notify_on_upgrade"] = raw["notify_on_upgrade"]
    if "check_interval_minutes" in raw and not isinstance(raw["check_interval_minutes"], bool):
        try:
            cfg["check_interval_minutes"] = max(1, int(raw["check_interval_minutes"]))
        except (TypeError, ValueError):
            pass


def _default_xdg_config_path() -> Path:
    xdg_home = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg_home:
        return Path(xdg_home) / "fractalpus" / "config.json"
    return Path.home() / ".config" / "fractalpus" / "config.json"


def _load_auto_upgrade_cfg(
    repo_root: Path | None,
    *,
    user_config_path: Path | None = None,
) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "enabled": False,
        "check_interval_minutes": 15,
        "allow_major": False,
        "notify_on_upgrade": True,
    }
    if user_config_path is not None:
        u_data = _read_json_dict(user_config_path)
        if isinstance(u_data.get("auto_upgrade"), dict):
            _apply_cfg_overlay(cfg, u_data["auto_upgrade"])
    else:
        for u_path in (Path.home() / ".fractalpus" / "config.json", _default_xdg_config_path()):
            u_data = _read_json_dict(u_path)
            if isinstance(u_data.get("auto_upgrade"), dict):
                _apply_cfg_overlay(cfg, u_data["auto_upgrade"])
    if repo_root is not None:
        r_data = _read_json_dict(repo_root / ".ops" / "fractalpus.json")
        if isinstance(r_data.get("auto_upgrade"), dict):
            _apply_cfg_overlay(cfg, r_data["auto_upgrade"])
    return cfg


def _is_self_repo_fast(repo_root: Path | None) -> bool:
    if repo_root is None:
        return False
    if not (repo_root / "fractalpus" / "local_self_upgrade.py").is_file():
        return False
    return (repo_root / "plugin.json").is_file()


def _is_lock_active(lock_path: Path, *, stale_after_sec: float = 600.0) -> bool:
    if not lock_path.is_file():
        return False
    try:
        info = json.loads(lock_path.read_text(encoding="utf-8", errors="replace"))
        created_ts = float(info.get("created_ts") or 0.0) if isinstance(info, dict) else 0.0
        if created_ts and (time.time() - created_ts) > stale_after_sec:
            return False
        return (time.time() - lock_path.stat().st_mtime) <= stale_after_sec
    except (OSError, ValueError, TypeError):
        return False


def _core_tuple(raw: Any) -> tuple[int, int, int] | None:
    if not isinstance(raw, str):
        return None
    m = _SEMVER_RE.match(raw.strip())
    if m is None:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _has_cached_eligible_upgrade(state: dict[str, Any], *, allow_major: bool) -> bool:
    inst = _core_tuple(state.get("installed_version"))
    latest = _core_tuple(state.get("latest_version"))
    if inst is None or latest is None or latest <= inst:
        return False
    return not (latest[0] > inst[0] and not allow_major)


def _spawn_background_upgrade(repo_root: Path | None) -> None:
    cmd = [sys.executable, "-m", "fractalpus", "auto-upgrade", "run", "--background", "--quiet"]
    if repo_root is not None:
        cmd.extend(["--repo", str(repo_root)])
    env = dict(os.environ)
    env["FRACTALPUS_AUTO_UPGRADE_WORKER"] = "1"
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": env,
        "shell": False,
        "close_fds": True,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = _WIN32_CREATE_NO_WINDOW | _WIN32_DETACHED_PROCESS
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen(cmd, **kwargs)
    except OSError:
        pass


def format_upgrade_notice(state: dict[str, Any]) -> str:
    up_from = str(state.get("upgraded_from") or "").strip().lstrip("vV")
    up_to = str(state.get("upgraded_to") or "").strip().lstrip("vV")
    if not up_from or not up_to:
        return ""
    if state.get("rolled_back") is True:
        return f"[AUTO-UPGRADE ROLLED BACK] Fractalpus v{up_from} -> v{up_to} (canary FAIL)"
    if state.get("status") == "upgraded":
        raw_canary = state.get("canary_ok")
        if raw_canary is True:
            canary = "canary 5/5 PASS"
        elif raw_canary is False:
            canary = "canary FAIL"
        else:
            canary = "canary unverified"
        return f"[AUTO-UPGRADED] Fractalpus v{up_from} -> v{up_to} ({canary})"
    return ""


def run_session_start_auto_upgrade(
    repo_root: Path | str | None = None,
    *,
    user_config_path: Path | None = None,
    state_dir: Path | None = None,
    spawn_fn: Callable[[Path | None], None] | None = None,
    now: datetime | None = None,
) -> str:
    """Non-blocking SessionStart check returning an optional 1-line upgrade notice."""
    root = Path(repo_root) if repo_root is not None else None
    cfg = _load_auto_upgrade_cfg(root, user_config_path=user_config_path)

    if state_dir is not None:
        base_dir = Path(state_dir)
    elif root is not None and (root / ".ops").is_dir():
        base_dir = root / ".ops"
    else:
        base_dir = Path.home() / ".fractalpus"

    state_path = base_dir / STATE_FILENAME
    ack_path = base_dir / ACK_FILENAME
    lock_path = base_dir / LOCK_FILENAME
    state = _read_json_dict(state_path)
    ack = _read_json_dict(ack_path)

    notice = ""
    if cfg.get("notify_on_upgrade") is True and state:
        up_to = str(state.get("upgraded_to") or "").strip()
        last_notified = str(
            ack.get("last_notified_version") or state.get("last_notified_version") or ""
        ).strip()
        if up_to and up_to != last_notified:
            notice = format_upgrade_notice(state)
            if notice:
                try:
                    _atomic_write_json(
                        ack_path,
                        {
                            "last_notified_version": up_to,
                            "acked_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        },
                    )
                except OSError:
                    pass

    if cfg.get("enabled") is not True:
        return notice
    if _is_self_repo_fast(root):
        return notice
    if _is_lock_active(lock_path):
        return notice

    cur_now = now or datetime.now(timezone.utc)
    next_check = _parse_utc(state.get("next_check_utc"))
    is_stale = next_check is None or cur_now >= next_check
    has_pending = _has_cached_eligible_upgrade(state, allow_major=(cfg.get("allow_major") is True))
    if is_stale or has_pending:
        spawner = spawn_fn or _spawn_background_upgrade
        spawner(root)

    return notice


def _self_test() -> int:
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ops = root / ".ops"
        ops.mkdir(parents=True, exist_ok=True)
        # 1. Default OFF must not spawn
        spawned: list[Any] = []
        msg_off = run_session_start_auto_upgrade(
            root,
            user_config_path=root / "no_user_cfg.json",
            state_dir=ops,
            spawn_fn=spawned.append,
        )
        assert msg_off == "", f"expected empty notice, got {msg_off!r}"
        assert spawned == [], "default-OFF must not spawn"

        # 2. Enabled + stale triggers background spawn
        (ops / "fractalpus.json").write_text(
            json.dumps({"auto_upgrade": {"enabled": True, "check_interval_minutes": 15}}),
            encoding="utf-8",
        )
        t_call = time.perf_counter()
        run_session_start_auto_upgrade(
            root,
            user_config_path=root / "no_user_cfg.json",
            state_dir=ops,
            spawn_fn=spawned.append,
        )
        call_ms = (time.perf_counter() - t_call) * 1000.0
        assert len(spawned) == 1, "expected 1 background spawn when enabled & stale"

        # 3. Notice emitted once for completed upgrade
        (ops / STATE_FILENAME).write_text(
            json.dumps(
                {
                    "status": "upgraded",
                    "upgraded_from": "5.3.0",
                    "upgraded_to": "5.3.1",
                    "canary_ok": True,
                    "rolled_back": False,
                    "next_check_utc": "2099-01-01T00:00:00Z",
                }
            ),
            encoding="utf-8",
        )
        n1 = run_session_start_auto_upgrade(
            root,
            user_config_path=root / "no_user_cfg.json",
            state_dir=ops,
            spawn_fn=spawned.append,
        )
        n2 = run_session_start_auto_upgrade(
            root,
            user_config_path=root / "no_user_cfg.json",
            state_dir=ops,
            spawn_fn=spawned.append,
        )
        assert "[AUTO-UPGRADED] Fractalpus v5.3.0 -> v5.3.1 (canary 5/5 PASS)" in n1
        assert n2 == "", "notice must only fire once per upgrade"

    total_ms = (time.perf_counter() - t0) * 1000.0
    print(f"PASS: session_auto_upgrade self-test (single_call={call_ms:.2f}ms total={total_ms:.2f}ms)")
    return 0


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        raise SystemExit(_self_test())
    raise SystemExit(0)
