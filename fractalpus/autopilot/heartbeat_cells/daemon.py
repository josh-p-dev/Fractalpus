"""HeartbeatSupervisorDaemon dataclass composing shift-card, rescue, rotation, and sweep cells."""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from fractalpus.bus.reap_orphans import card_worktree
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

from ._common import _append_jsonl, _f, _now_ts, _read_json, _utc_iso
from .card_state import (
    _is_card_inactive,
    _latest_done_sentinel_ts,
    _parse_ts_epoch,
    _query_live_conv_state,
    resolve_default_shifts_dir,
)
from .governor import (
    DynamicResourceGovernor,
    _has_active_worktree_subprocess,
    _resolve_windowless_executable,
    compute_repo_activity_fingerprint,  # noqa: F401
)
from .rescue import _RescueMixin
from .rotation import _RotationMixin
from .sweep import _SweepMixin

_ARCHIVE_DIR_NAMES = frozenset({"archive", "_archive", "_archive_legacy"})


@dataclass
class HeartbeatSupervisorDaemon(_SweepMixin, _RescueMixin, _RotationMixin):
    """Autonomic 120s-nudge / 240s-rescue+archive supervisor for active shift lanes."""

    repo_root: Path = field(default_factory=lambda: Path.cwd().resolve())
    shifts_dir: Path | str | None = None
    brain_dir: Path = field(
        default_factory=lambda: Path.home() / ".gemini" / "antigravity" / "brain"
    )
    state_path: Path | None = None
    events_path: Path | None = None
    interval: int = 15
    nudge_sec: int = 120
    rescue_sec: int = 240
    max_watch_age_sec: float = 3600.0
    dry_run: bool = False
    use_jev: bool = True
    governor: DynamicResourceGovernor | None = None
    subprocess_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None
    active_process_checker: Callable[[str | Path | None], bool] | None = None
    live_state_checker: Callable[[str], str] | None = None
    parent_push_dispatcher: Callable[[str, dict[str, Any]], Any] | None = None
    clock: Callable[[], float] = _now_ts
    stuck_swarm_detector: Any | None = None
    pr_backlog_checker: Callable[[], list[dict[str, Any]]] | None = None
    cos_wedge_sec: float = 180.0
    green_pr_backlog_count: int = 3
    green_pr_backlog_age_sec: float = 300.0
    zombie_archive_age_sec: float = 300.0
    failover_l0_cids: list[str] | tuple[str, ...] | None = None
    idle_backoff_ceiling_sec: float = 300.0

    def __post_init__(self) -> None:
        resolve_shifts = _f("resolve_default_shifts_dir", resolve_default_shifts_dir)
        gov_cls = _f("DynamicResourceGovernor", DynamicResourceGovernor)
        proc_chk = _f("_has_active_worktree_subprocess", _has_active_worktree_subprocess)
        live_chk = _f("_query_live_conv_state", _query_live_conv_state)

        self.repo_root = Path(self.repo_root).expanduser().resolve()
        if self.shifts_dir is None:
            self.shifts_dir = resolve_shifts(self.repo_root)
        else:
            self.shifts_dir = Path(self.shifts_dir).expanduser()
        self.brain_dir = Path(self.brain_dir).expanduser()
        if self.state_path is None:
            self.state_path = self.repo_root / ".ops" / "autopilot" / "heartbeat_state.json"
        else:
            self.state_path = Path(self.state_path)
        if self.events_path is None:
            self.events_path = self.repo_root / ".ops" / "autopilot" / "heartbeat_events.jsonl"
        else:
            self.events_path = Path(self.events_path)
        if self.governor is None:
            self.governor = gov_cls(repo_root=self.repo_root, clock=self.clock)
        custom_runner = self.subprocess_runner is not None
        self._uses_custom_subprocess_runner = custom_runner
        if self.subprocess_runner is None:
            self.subprocess_runner = self._default_run_cmd
        if self.active_process_checker is None:
            self.active_process_checker = proc_chk
        if self.live_state_checker is None:
            self.live_state_checker = (
                (lambda _cid: "") if custom_runner else live_chk
            )
        self._card_cache: dict[str, tuple[int, int, dict[str, Any] | None]] = {}
        self._idle_streak: int = 0
        self._last_idle_fingerprint: tuple[tuple[str, int, int], ...] | None = None

    def _live_state(self, cid: str) -> str:
        try:
            raw = self.live_state_checker(cid) if self.live_state_checker else None
            return str(raw or "").strip().upper().removeprefix("RUN_STATE_")
        except Exception:
            return ""

    def _default_run_cmd(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        from fractalpus.autopilot.stuck_swarm_detector import resolve_gh_timeout_seconds

        sub = _f("subprocess", subprocess)
        silent_kwargs = _f("windows_silent_subprocess_kwargs", windows_silent_subprocess_kwargs)
        resolved_cmd = list(cmd)
        if resolved_cmd:
            resolved_cmd[0] = _resolve_windowless_executable(resolved_cmd[0])
        return sub.run(
            resolved_cmd,
            **silent_kwargs(),
            cwd=str(self.repo_root),
            capture_output=True,
            text=True,
            timeout=resolve_gh_timeout_seconds(30.0),
            check=False,
        )

    def _scan_shift_cards(self) -> list[tuple[Path, dict[str, Any], str, float]]:
        """Single-pass os.scandir() scan of top-level shift JSON cards with (mtime_ns, size) caching.

        Skips archive directories and non-.json files (e.g. .lock/.tmp) without extra stat calls.
        """
        read_json = _f("_read_json", _read_json)
        if not self.shifts_dir.is_dir():
            return []

        cache = getattr(self, "_card_cache", None)
        if cache is None:
            cache = {}
            self._card_cache = cache

        entries: list[tuple[str, Path, int, int, float]] = []
        seen_keys: set[str] = set()
        try:
            with os.scandir(self.shifts_dir) as it:
                for de in it:
                    name = de.name
                    if name in _ARCHIVE_DIR_NAMES or not name.endswith(".json"):
                        continue
                    try:
                        if not de.is_file(follow_symlinks=False):
                            continue
                        st = de.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    path_str = de.path
                    seen_keys.add(path_str)
                    entries.append((path_str, Path(path_str), st.st_mtime_ns, st.st_size, st.st_mtime))
        except OSError:
            return []

        # Prune cache entries for files removed or archived since the previous scan.
        for stale_key in list(cache.keys()):
            if stale_key not in seen_keys:
                cache.pop(stale_key, None)

        entries.sort(key=lambda item: item[0])
        loaded: list[tuple[Path, dict[str, Any], str, float]] = []
        for path_str, path, mtime_ns, size, mtime in entries:
            cached = cache.get(path_str)
            if cached is not None and cached[0] == mtime_ns and cached[1] == size:
                data = cached[2]
            else:
                raw = read_json(path, None)
                data = raw if isinstance(raw, dict) else None
                cache[path_str] = (mtime_ns, size, data)
            if data is None:
                continue
            cid = str(data.get("cid") or data.get("conversation_id") or "").strip()
            loaded.append((path, data, cid, mtime))
        return loaded

    def _load_cards_snapshot(self) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
        """Load (all_cards_by_cid, active_cards) in a single cached scan."""
        inactive_fn = _f("_is_card_inactive", _is_card_inactive)
        now = self.clock()
        loaded = self._scan_shift_cards()
        all_cards: dict[str, dict[str, Any]] = {}
        raw_by_cid: dict[str, dict[str, Any]] = {}
        for path, data, cid, _mtime in loaded:
            if not cid:
                continue
            card = dict(data)
            card["_card_path"] = str(path)
            card["cid"] = cid
            all_cards[cid] = card
            raw_by_cid[cid] = data

        cards: list[dict[str, Any]] = []
        for path, data, cid, mtime in loaded:
            if not cid:
                continue
            # Cheap in-memory filters BEFORE touching disk for DONE.json sentinels.
            if inactive_fn(data):
                continue
            if str(data.get("level") or "").strip().upper() == "L0":
                continue
            parent_cid = str(
                data.get("parent_cid") or data.get("parent_conversation_id") or ""
            ).strip()
            if parent_cid and parent_cid in raw_by_cid and inactive_fn(raw_by_cid[parent_cid]):
                continue
            if (
                self.max_watch_age_sec > 0
                and mtime > 0.0
                and (now - mtime) > self.max_watch_age_sec
                and not str(data.get("latest_child_done_ts") or "").strip()
                and data.get("child_done_age_sec") is None
            ):
                continue
            if self._is_entry_completed_or_inactive(data):
                continue
            cards.append(all_cards[cid])
        return all_cards, cards

    def _iter_active_shift_cards(self) -> list[dict[str, Any]]:
        _all_cards, active_cards = self._load_cards_snapshot()
        return active_cards

    def _resolve_transcript_path(self, cid: str, card: dict[str, Any] | None = None) -> Path | None:
        candidates: list[Path] = []
        if card:
            for key in ("transcript_path", "transcript"):
                raw = card.get(key)
                if raw:
                    candidates.append(Path(str(raw)))
        candidates.extend(
            [
                self.shifts_dir / cid / "transcript.jsonl",
                self.brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl",
                self.brain_dir / cid / "transcript.jsonl",
            ]
        )
        for cand in candidates:
            if cand.is_file():
                return cand
        return None

    def _load_all_shift_cards_by_cid(self) -> dict[str, dict[str, Any]]:
        """Load all valid JSON dict shift cards (active + inactive) keyed by cid."""
        all_cards: dict[str, dict[str, Any]] = {}
        for path, data, cid, _mtime in self._scan_shift_cards():
            if not cid:
                continue
            card = dict(data)
            card["_card_path"] = str(path)
            card["cid"] = cid
            all_cards[cid] = card
        return all_cards

    def _latest_auxiliary_activity_mtime(
        self,
        cid: str,
        card: dict[str, Any] | None = None,
    ) -> float:
        """Check latest mtime across steps/, .ops/astra_runs/, and worktree .git/index."""
        cw_fn = _f("card_worktree", card_worktree)
        best = 0.0
        for steps_dir in (
            self.brain_dir / cid / ".system_generated" / "steps",
            self.brain_dir / cid / "steps",
            self.shifts_dir / cid / "steps",
        ):
            try:
                if steps_dir.is_dir():
                    best = max(best, steps_dir.stat().st_mtime)
                    for child in steps_dir.iterdir():
                        try:
                            best = max(best, child.stat().st_mtime)
                        except OSError:
                            continue
            except OSError:
                continue

        astra_dir = self.repo_root / ".ops" / "astra_runs"
        try:
            if astra_dir.is_dir():
                for child in astra_dir.iterdir():
                    if cid in child.name:
                        try:
                            best = max(best, child.stat().st_mtime)
                        except OSError:
                            continue
        except OSError:
            pass

        raw_wt = cw_fn(card or {})
        if raw_wt:
            wt = Path(str(raw_wt))
            git_entry = wt / ".git"
            try:
                if git_entry.is_dir():
                    idx_path = git_entry / "index"
                    if idx_path.is_file():
                        best = max(best, idx_path.stat().st_mtime)
                elif git_entry.is_file():
                    raw_txt = git_entry.read_text(encoding="utf-8", errors="replace").strip()
                    if raw_txt.lower().startswith("gitdir:"):
                        gd_raw = raw_txt.split(":", 1)[1].strip()
                        gd_path = Path(gd_raw)
                        if not gd_path.is_absolute():
                            gd_path = (wt / gd_path).resolve()
                        idx_path = gd_path / "index"
                        if idx_path.is_file():
                            best = max(best, idx_path.stat().st_mtime)
            except OSError:
                pass
        return best

    def _transcript_silence_age(
        self,
        cid: str,
        card_path: Path,
        card: dict[str, Any] | None = None,
    ) -> tuple[float, str]:
        parse_ts = _f("_parse_ts_epoch", _parse_ts_epoch)
        now = self.clock()
        aux_mtime = self._latest_auxiliary_activity_mtime(cid, card)
        transcript_path = self._resolve_transcript_path(cid, card)
        card_activity = parse_ts((card or {}).get("last_activity_epoch"))
        latest = max(aux_mtime, card_activity or 0.0)
        if transcript_path:
            latest = max(latest, transcript_path.stat().st_mtime)
        source = str(transcript_path or card_path)
        if card is not None:
            raw_silence = card.get("silence_age_sec")
            if (
                raw_silence is not None
                and not isinstance(raw_silence, bool)
                and isinstance(raw_silence, (int, float))
            ):
                base_age = max(0.0, float(raw_silence))
                if latest > 0.0:
                    return min(base_age, max(0.0, now - latest)), source
                return base_age, source
        if transcript_path or card_activity:
            return max(0.0, now - latest), source
        if card_path.is_file():
            latest = max(card_path.stat().st_mtime, aux_mtime)
            return max(0.0, now - latest), str(card_path)
        if aux_mtime > 0.0:
            return max(0.0, now - aux_mtime), ""
        return 0.0, ""

    def _emit(self, event: dict[str, Any]) -> None:
        utc_iso = _f("_utc_iso", _utc_iso)
        append_jsonl = _f("_append_jsonl", _append_jsonl)
        record = {"ts": utc_iso(self.clock()), **event}
        append_jsonl(self.events_path, record)  # type: ignore[arg-type]

    def _resolve_manifest_path(self, raw_path: str | Path, card: dict[str, Any]) -> Path | None:
        p = Path(str(raw_path)).expanduser()
        if p.is_absolute():
            return p if p.is_file() else None
        card_path_raw = card.get("_card_path")
        candidates: list[Path] = []
        if card_path_raw:
            candidates.append((Path(str(card_path_raw)).parent / p).resolve())
        candidates.append((self.repo_root / p).resolve())
        for cand in candidates:
            if cand.is_file():
                return cand
        return None

    def _normalize_manifest_entries(self, raw: Any) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        if isinstance(raw, list):
            items = raw
        elif isinstance(raw, dict):
            extracted: list[Any] | None = None
            for key in ("children", "child_cids", "launched_children", "lanes", "entries"):
                val = raw.get(key)
                if isinstance(val, list):
                    extracted = val
                    break
            if extracted is not None:
                items = extracted
            else:
                items = []
                for k, v in raw.items():
                    if isinstance(v, dict):
                        entry = dict(v)
                        entry.setdefault("cid", str(k))
                        items.append(entry)
        else:
            return entries

        for item in items:
            if isinstance(item, str):
                cid = item.strip()
                if cid:
                    entries.append({"cid": cid})
            elif isinstance(item, dict):
                cid = str(item.get("cid") or item.get("conversation_id") or "").strip()
                if cid:
                    entry = dict(item)
                    entry["cid"] = cid
                    entries.append(entry)
        return entries

    def _extract_manifest_children(self, card: dict[str, Any]) -> list[dict[str, Any]]:
        """Extract child entries from manifest files and inline child fields (fail-open)."""
        read_json = _f("_read_json", _read_json)
        entries: list[dict[str, Any]] = []
        for key in ("child_manifest", "child_manifest_path", "manifest_path"):
            raw = card.get(key)
            if isinstance(raw, (str, Path)) and str(raw).strip():
                resolved = self._resolve_manifest_path(raw, card)
                if resolved is not None:
                    data = read_json(resolved, None)
                    if data is not None:
                        entries.extend(self._normalize_manifest_entries(data))
            elif isinstance(raw, (list, dict)):
                entries.extend(self._normalize_manifest_entries(raw))

        for key in ("children", "child_cids", "launched_children"):
            raw = card.get(key)
            if raw is not None:
                entries.extend(self._normalize_manifest_entries(raw))
        return entries

    def _is_entry_completed_or_inactive(self, entry: dict[str, Any]) -> bool:
        inactive_fn = _f("_is_card_inactive", _is_card_inactive)
        sentinel_fn = _f("_latest_done_sentinel_ts", _latest_done_sentinel_ts)
        return inactive_fn(entry) or sentinel_fn(entry) > 0

    def _record_merkle(self, payload: dict[str, Any]) -> None:
        """Lazy, fail-open Merkle provenance recording for supervisor actions."""
        try:
            from fractalpus.merkle_provenance import MerkleProvenanceLedger

            ledger = MerkleProvenanceLedger(self.repo_root / ".ops" / "merkle_provenance.jsonl")
            ledger.record_action("custom", "autopilot.heartbeat_supervisor", payload)
        except Exception:
            pass

    def run_once(self) -> dict[str, Any]:
        """Run base heartbeat sweep followed by the stuck-swarm / CoS-failover detector sweep."""
        result = super().run_once()
        if result.get("idle") and self.pr_backlog_checker is None:
            result.setdefault("stuck_swarm_events", [])
            return result
        base_actions = result.get("actions", [])
        protected_cids = {
            str(a.get("cid"))
            for a in base_actions
            if a.get("cid")
            and a.get("action")
            in {
                "skip_waiting_on_active_child",
                "skip_post_child_done_grace",
                "skip_active_subprocess",
                "skip_live_running",
                "rescue_and_retire",
            }
        }
        already_nudged_cids = {
            str(a.get("cid"))
            for a in base_actions
            if a.get("cid") and a.get("action") == "nudge"
        }

        detector = self.stuck_swarm_detector
        if detector is None:
            from fractalpus.autopilot.stuck_swarm_detector import StuckSwarmDetector

            bus_sender: Callable[..., Any] | None = None
            retire_runner: Callable[[list[str]], Any] | None = None
            if self._uses_custom_subprocess_runner and self.subprocess_runner is not None:
                runner = self.subprocess_runner

                def _bus_sender(target_cid: str, kind: str, payload: dict[str, Any]) -> Any:
                    if str(kind) == "stuck_swarm_nudge" and target_cid in already_nudged_cids:
                        return None
                    cmd = [
                        "fractalpus",
                        "bus",
                        "send",
                        "--to",
                        target_cid,
                        "--kind",
                        str(kind),
                        "--message",
                        json.dumps(payload, sort_keys=True),
                    ]
                    return runner(cmd)

                bus_sender = _bus_sender
                retire_runner = runner

            def _detector_live_state(cid: str) -> str:
                if cid in protected_cids:
                    return "RUNNING"
                return self.live_state_checker(cid) if self.live_state_checker else ""

            detector = StuckSwarmDetector(
                repo_root=self.repo_root,
                shifts_dir=self.shifts_dir,
                state_path=self.repo_root / ".ops" / "autopilot" / "stuck_swarm_state.json",
                clock=self.clock,
                bus_sender=bus_sender,
                pr_backlog_checker=self.pr_backlog_checker,
                retire_runner=retire_runner,
                active_process_checker=self.active_process_checker,
                live_state_checker=_detector_live_state,
                failover_l0_cids=self.failover_l0_cids,
                nudge_threshold_sec=float(self.nudge_sec),
                escalate_threshold_sec=float(self.rescue_sec),
                cos_wedge_threshold_sec=float(self.cos_wedge_sec),
                green_pr_backlog_count=int(self.green_pr_backlog_count),
                green_pr_backlog_age_sec=float(self.green_pr_backlog_age_sec),
                zombie_archive_age_sec=float(self.zombie_archive_age_sec),
                dry_run=self.dry_run,
            )

        all_cards = self._load_all_shift_cards_by_cid()
        if protected_cids:
            detector_cards = {
                cid: (
                    {**card, "run_state": "RUN_STATE_RUNNING"}
                    if cid in protected_cids
                    else card
                )
                for cid, card in all_cards.items()
            }
        else:
            detector_cards = all_cards
        check_prs = (self.pr_backlog_checker is not None) or (
            not self._uses_custom_subprocess_runner
        )
        stuck_events = detector.sweep(detector_cards, check_prs=check_prs)
        for event in stuck_events:
            self._emit(event)
        result["stuck_swarm_events"] = stuck_events
        return result

    def run_daemon(self, *, max_iterations: int | None = None) -> list[dict[str, Any]]:
        """Run continuous supervisor loop until interrupted or ``max_iterations`` reached."""
        t = _f("time", time)
        results: list[dict[str, Any]] = []
        iteration = 0
        while max_iterations is None or iteration < max_iterations:
            res = self.run_once()
            results.append(res)
            iteration += 1
            if max_iterations is not None and iteration >= max_iterations:
                break
            t.sleep(float(res.get("next_sleep_sec", max(1, int(self.interval)))))
        return results
