"""Repo-isolated stigmergic pheromone blackboard (`fractalpus.pheromones`).

Pure Python 3.10+ stdlib implementation providing:
- ``PheromoneEntry``: exponentially decaying pheromone record with optional TTL.
- ``PheromoneSignal``: aggregated attract/repel/claim signal for a key.
- ``PheromoneBlackboard``: repo-isolated, exponentially decaying stigmergic
  blackboard with atomic lockfile + fsync + ``os.replace`` task claiming.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import math
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from fractalpus.stigmergic_board.privacy import (
    LeakageError,
    sanitize_public_text,
)

__all__ = [
    "LeakageError",
    "PheromoneEntry",
    "PheromoneSignal",
    "PheromoneBlackboard",
    "resolve_default_repo_id",
    "sanitize_public_text",
    "run_self_test",
    "main",
]

_SAFE_REPO_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_REPO_ID_CLEAN_RE = re.compile(r"[^A-Za-z0-9._-]+")
_VALID_PHEROMONE_KINDS = frozenset({"attract", "repel", "claim"})


def resolve_default_repo_id(repo_root: str | Path) -> str:
    """Derive a safe, deterministic pheromone ``repo_id`` from ``repo_root``."""
    name = Path(repo_root).resolve().name
    cleaned = _REPO_ID_CLEAN_RE.sub("_", name).strip("._-")[:128]
    if cleaned and _SAFE_REPO_ID_RE.fullmatch(cleaned):
        return cleaned
    return "fractalpus"


# ---------------------------------------------------------------------------
# PheromoneBlackboard (Stigmergy)
# ---------------------------------------------------------------------------


@dataclass
class PheromoneEntry:
    key: str
    kind: str
    strength: float
    deposited_at: float
    agent_id: str = "system"
    reason: str = ""
    ttl_s: float | None = None

    def decayed_strength(self, now: float, decay_rate: float) -> float:
        dt = max(0.0, float(now) - float(self.deposited_at))
        if self.ttl_s is not None and dt >= self.ttl_s:
            return 0.0
        return float(self.strength) * math.exp(-float(decay_rate) * dt)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.kind,
            "strength": float(self.strength),
            "deposited_at": float(self.deposited_at),
            "agent_id": self.agent_id,
            "reason": self.reason,
            "ttl_s": self.ttl_s,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PheromoneEntry:
        return cls(
            key=str(data["key"]),
            kind=str(data["kind"]),
            strength=float(data["strength"]),
            deposited_at=float(data["deposited_at"]),
            agent_id=str(data.get("agent_id", "system")),
            reason=str(data.get("reason", "")),
            ttl_s=float(data["ttl_s"]) if data.get("ttl_s") is not None else None,
        )


@dataclass
class PheromoneSignal:
    key: str
    attract: float
    repel: float
    claim: float
    net_score: float
    active_claims: list[dict[str, Any]]
    is_claimed: bool


class PheromoneBlackboard:
    """Repo-isolated, exponentially decaying stigmergic blackboard."""

    def __init__(
        self,
        store_dir: str | Path,
        repo_id: str,
        *,
        decay_rate: float = 0.05,
        prune_threshold: float = 1e-6,
    ) -> None:
        if not isinstance(repo_id, str) or not _SAFE_REPO_ID_RE.fullmatch(repo_id):
            raise ValueError(f"Invalid repo_id: {repo_id!r}")
        if decay_rate < 0.0 or not math.isfinite(decay_rate):
            raise ValueError(f"Invalid decay_rate: {decay_rate!r}")
        self.store_dir = Path(store_dir)
        self.store_dir.mkdir(parents=True, exist_ok=True)
        self.repo_id = repo_id
        self.decay_rate = float(decay_rate)
        self.prune_threshold = float(prune_threshold)
        self.store_path = self.store_dir / f"{repo_id}.pheromones.json"
        self.lock_path = self.store_dir / f"{repo_id}.pheromones.lock"

    @staticmethod
    def _is_pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        if os.name == "nt":
            import ctypes
            kernel32 = ctypes.windll.kernel32
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if handle:
                try:
                    exit_code = ctypes.c_ulong()
                    if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                        return exit_code.value == STILL_ACTIVE
                    return True
                finally:
                    kernel32.CloseHandle(handle)
            err = kernel32.GetLastError()
            return err == 5  # ERROR_ACCESS_DENIED => process exists
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    def _acquire_lock(self, timeout_s: float = 5.0, stale_after_s: float = 30.0) -> int:
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                fd = os.open(
                    str(self.lock_path),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                )
                try:
                    os.write(fd, f"{os.getpid()}:{time.time()}\n".encode("utf-8"))
                    os.fsync(fd)
                except OSError:
                    pass
                return fd
            except FileExistsError:
                is_stale = False
                try:
                    st = self.lock_path.stat()
                    if time.time() - st.st_mtime > stale_after_s:
                        is_stale = True
                    else:
                        content = self.lock_path.read_text(encoding="utf-8").strip()
                        pid_str = content.split(":", 1)[0]
                        if pid_str.isdigit() and not self._is_pid_alive(int(pid_str)):
                            is_stale = True
                except (FileNotFoundError, OSError, ValueError):
                    pass
                if is_stale:
                    try:
                        os.unlink(self.lock_path)
                    except (FileNotFoundError, OSError):
                        pass
                    continue
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out acquiring lock {self.lock_path}")
                time.sleep(0.01)

    def _release_lock(self, fd: int) -> None:
        try:
            os.close(fd)
        finally:
            for _ in range(10):
                try:
                    os.unlink(self.lock_path)
                    break
                except FileNotFoundError:
                    break
                except PermissionError:
                    time.sleep(0.002)
                except OSError:
                    break

    def _read_entries(self) -> list[PheromoneEntry]:
        if not self.store_path.exists():
            return []
        raw = json.loads(self.store_path.read_text(encoding="utf-8"))
        return [PheromoneEntry.from_dict(e) for e in raw.get("entries", [])]

    def _write_entries_atomic(self, entries: list[PheromoneEntry], now: float) -> None:
        kept = [
            e.to_dict()
            for e in entries
            if e.decayed_strength(now, self.decay_rate) >= self.prune_threshold
        ]
        payload = json.dumps({"repo_id": self.repo_id, "entries": kept}, sort_keys=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.store_dir),
            prefix=f".{self.repo_id}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.store_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def deposit(
        self,
        key: str,
        strength: float,
        kind: str = "attract",
        *,
        agent_id: str = "system",
        reason: str = "",
        ttl_s: float | None = None,
        now: float | None = None,
    ) -> PheromoneEntry:
        if kind not in _VALID_PHEROMONE_KINDS:
            raise ValueError(f"Invalid pheromone kind: {kind!r}")
        if not math.isfinite(strength) or strength < 0.0:
            raise ValueError(f"Invalid strength: {strength!r}")
        ts = time.time() if now is None else float(now)
        safe_key = sanitize_public_text(key)
        safe_reason = sanitize_public_text(reason)
        entry = PheromoneEntry(
            key=safe_key,
            kind=kind,
            strength=float(strength),
            deposited_at=ts,
            agent_id=sanitize_public_text(agent_id),
            reason=safe_reason,
            ttl_s=ttl_s,
        )
        lock_fd = self._acquire_lock()
        try:
            entries = self._read_entries()
            entries.append(entry)
            self._write_entries_atomic(entries, ts)
        finally:
            self._release_lock(lock_fd)
        return entry

    def deposit_repulsion(
        self,
        key: str,
        strength: float,
        *,
        reason: str = "",
        agent_id: str = "system",
        now: float | None = None,
    ) -> PheromoneEntry:
        return self.deposit(
            key,
            strength,
            kind="repel",
            agent_id=agent_id,
            reason=reason,
            now=now,
        )

    def reinforce(
        self,
        key: str,
        delta: float = 0.5,
        *,
        kind: str = "attract",
        agent_id: str = "system",
        reason: str = "",
        ttl_s: float | None = None,
        now: float | None = None,
    ) -> PheromoneEntry:
        """Reinforce a key with an exponentially decaying attract or repel delta."""
        if kind not in ("attract", "repel"):
            raise ValueError(f"Invalid reinforcement kind: {kind!r}")
        if not math.isfinite(delta) or delta <= 0.0:
            raise ValueError(f"Invalid reinforcement delta: {delta!r}")
        return self.deposit(
            key,
            float(delta),
            kind=kind,
            agent_id=agent_id,
            reason=reason,
            ttl_s=ttl_s,
            now=now,
        )

    def decay_and_prune(self, *, now: float | None = None) -> int:
        """Apply exponential decay and prune expired/sub-threshold entries atomically."""
        ts = time.time() if now is None else float(now)
        if not self.store_path.exists():
            return 0
        lock_fd = self._acquire_lock()
        try:
            entries = self._read_entries()
            kept_count = sum(
                1
                for e in entries
                if e.decayed_strength(ts, self.decay_rate) >= self.prune_threshold
            )
            pruned = len(entries) - kept_count
            if pruned > 0:
                self._write_entries_atomic(entries, ts)
            return pruned
        finally:
            self._release_lock(lock_fd)

    def summarize_signals(
        self,
        keys: Sequence[str] | None = None,
        *,
        now: float | None = None,
        limit: int = 8,
    ) -> dict[str, PheromoneSignal]:
        """Read once under lock and return top non-zero decayed pheromone signals."""
        if limit <= 0 or not self.store_path.exists():
            return {}
        ts = time.time() if now is None else float(now)
        safe_filter = (
            {sanitize_public_text(k, strict=True) for k in keys if str(k).strip()}
            if keys is not None
            else None
        )
        lock_fd = self._acquire_lock()
        try:
            entries = self._read_entries()
        finally:
            self._release_lock(lock_fd)

        def _matches_filter(entry_key: str) -> bool:
            if safe_filter is None:
                return True
            if entry_key in safe_filter:
                return True
            norm_key = entry_key.removeprefix("file:").replace("\\", "/").lstrip("./")
            for pat in safe_filter:
                norm_pat = pat.removeprefix("file:").replace("\\", "/").lstrip("./")
                if entry_key == pat or norm_key == norm_pat:
                    return True
                if fnmatch.fnmatchcase(norm_key, norm_pat):
                    return True
                if norm_pat.endswith("/**") and norm_key.startswith(norm_pat[:-2]):
                    return True
            return False

        candidate_keys = sorted({e.key for e in entries if _matches_filter(e.key)})
        scored: list[PheromoneSignal] = []
        for k in candidate_keys:
            sig = self._sense_from_entries(entries, k, ts)
            if sig.attract > 0.0 or sig.repel > 0.0 or sig.claim > 0.0:
                scored.append(sig)
        scored.sort(
            key=lambda s: (-abs(s.net_score), -s.repel, -s.claim, s.key)
        )
        return {s.key: s for s in scored[:limit]}

    def _sense_from_entries(
        self,
        entries: list[PheromoneEntry],
        key: str,
        now: float,
    ) -> PheromoneSignal:
        attract = 0.0
        repel = 0.0
        claim = 0.0
        active_claims: list[dict[str, Any]] = []
        for e in entries:
            if e.key != key:
                continue
            val = e.decayed_strength(now, self.decay_rate)
            if val <= 0.0:
                continue
            if e.kind == "attract":
                attract += val
            elif e.kind == "repel":
                repel += val
            elif e.kind == "claim":
                claim += val
                active_claims.append(
                    {
                        "agent_id": e.agent_id,
                        "strength": val,
                        "deposited_at": e.deposited_at,
                        "ttl_s": e.ttl_s,
                    }
                )
        return PheromoneSignal(
            key=key,
            attract=attract,
            repel=repel,
            claim=claim,
            net_score=attract - repel,
            active_claims=active_claims,
            is_claimed=len(active_claims) > 0,
        )

    def sense(self, key: str, *, now: float | None = None) -> PheromoneSignal:
        safe_key = sanitize_public_text(key, strict=True)
        ts = time.time() if now is None else float(now)
        lock_fd = self._acquire_lock()
        try:
            entries = self._read_entries()
        finally:
            self._release_lock(lock_fd)
        return self._sense_from_entries(entries, safe_key, ts)

    def claim_task(
        self,
        agent_id: str,
        candidates: Sequence[str],
        *,
        ttl_s: float = 60.0,
        now: float | None = None,
    ) -> str | None:
        safe_agent_id = sanitize_public_text(agent_id, strict=True)
        safe_candidates = [sanitize_public_text(c, strict=True) for c in candidates]
        ts = time.time() if now is None else float(now)
        lock_fd = self._acquire_lock()
        try:
            entries = self._read_entries()
            best_key: str | None = None
            best_score = -math.inf

            for cand in safe_candidates:
                sig = self._sense_from_entries(entries, cand, ts)
                claimed_by_other = any(
                    c["agent_id"] != safe_agent_id for c in sig.active_claims
                )
                if claimed_by_other:
                    continue
                if sig.repel > 0.0 and sig.repel > sig.attract:
                    continue
                if sig.net_score > best_score:
                    best_score = sig.net_score
                    best_key = cand

            if best_key is None:
                return None

            entries.append(
                PheromoneEntry(
                    key=best_key,
                    kind="claim",
                    strength=1.0,
                    deposited_at=ts,
                    agent_id=safe_agent_id,
                    reason="task_claim",
                    ttl_s=float(ttl_s),
                )
            )
            self._write_entries_atomic(entries, ts)
            return best_key
        finally:
            self._release_lock(lock_fd)

    def release_claim(
        self,
        agent_id: str,
        key: str,
        *,
        now: float | None = None,
    ) -> bool:
        safe_agent_id = sanitize_public_text(agent_id, strict=True)
        safe_key = sanitize_public_text(key, strict=True)
        ts = time.time() if now is None else float(now)
        lock_fd = self._acquire_lock()
        try:
            entries = self._read_entries()
            new_entries = [
                e
                for e in entries
                if not (e.key == safe_key and e.kind == "claim" and e.agent_id == safe_agent_id)
            ]
            removed = len(new_entries) != len(entries)
            if removed:
                self._write_entries_atomic(new_entries, ts)
            return removed
        finally:
            self._release_lock(lock_fd)


# ---------------------------------------------------------------------------
# Self-Test & CLI Entrypoint
# ---------------------------------------------------------------------------


def run_self_test() -> dict[str, Any]:
    """Run deterministic self-tests for fractalpus.pheromones."""
    with tempfile.TemporaryDirectory() as tmpdir:
        bb = PheromoneBlackboard(tmpdir, "test_repo", decay_rate=0.1)
        bb.deposit("task_1", 2.0, "attract", now=100.0)
        claimed = bb.claim_task("agent_a", ["task_1"], ttl_s=30.0, now=100.0)
        assert claimed == "task_1"
        blocked = bb.claim_task("agent_b", ["task_1"], ttl_s=30.0, now=105.0)
        assert blocked is None
        sig_later = bb.sense("task_1", now=110.0)
        assert sig_later.attract < 2.0
        released = bb.release_claim("agent_a", "task_1", now=110.0)
        assert released is True

    sample_win = "C:" + "\\Users\\" + "sample_user\\repo"
    assert "<USER_HOME>" in sanitize_public_text(sample_win)

    return {
        "ok": True,
        "repo_id": "test_repo",
        "attract_after_decay": sig_later.attract,
        "claim_released": released,
        "tokens_used": 0,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus.pheromones")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.self_test:
        try:
            receipt = run_self_test()
            print(json.dumps(receipt, sort_keys=True))
            return 0
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True))
            return 1
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
