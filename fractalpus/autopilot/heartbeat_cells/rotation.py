"""Pre-compaction 4-tier (L0..L3) shift rotation evaluation, alerting, and autonomic execution."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from fractalpus.autopilot.multi_repo_hub import resolve_repo_scoped_parent_cid
from fractalpus.bus.reap_orphans import card_worktree
from fractalpus.bus_io import file_lock
from fractalpus.capsules.handoff import (
    MAX_HANDOFF_JSON_BYTES,
    MAX_HANDOFF_MD_BYTES,
    reap_orphaned_staleness_locks,
)
from fractalpus.slash_command_format import format_slash_command

from ._common import (
    RED_ROTATION_ALERT_COOLDOWN_SEC,
    _f,
    _read_json,
    _safe_inbox_cid,
    _utc_iso,
    _write_json_atomic,
)

ALL_ROTATION_LEVELS: tuple[str, ...] = ("L0", "L1", "L2", "L3")
YELLOW_ROTATION_ALERT_COOLDOWN_SEC: float = 300.0
RED_AUTO_ROTATION_GRACE_SEC: float = 60.0
AUTO_ROTATION_RETRY_COOLDOWN_SEC: float = 120.0
_SLOT_SHIFT_NUM_RE = re.compile(r"^(.*?)(_s|_shift)(\d+)$", re.IGNORECASE)


def _normalize_repo_root(repo_root: str | Path | None) -> str:
    """Normalize a repository root path for cross-OS comparison and keying."""
    raw = str(repo_root or "").strip()
    if not raw:
        return ""
    try:
        resolved = str(Path(raw).expanduser().resolve())
    except OSError:
        resolved = os.path.abspath(raw)
    return os.path.normcase(resolved) if os.name == "nt" else resolved


def _rotation_single_flight_key(
    repo_root: str | Path | None,
    source_cid: str,
    target_slot: str,
) -> str:
    """Build a deterministic single-flight lock/claim key scoped to (repo_root, source_cid, target_slot)."""
    norm_repo = _normalize_repo_root(repo_root)
    norm_cid = str(source_cid or "").strip().lower()
    norm_slot = str(target_slot or "").strip().lower()
    digest = hashlib.sha256(f"{norm_repo}|{norm_cid}|{norm_slot}".encode()).hexdigest()[:24]
    safe_cid_fn = _f("_safe_inbox_cid", _safe_inbox_cid)
    cid_prefix = safe_cid_fn(norm_cid)[:16] or "unknown"
    return f"{cid_prefix}_{digest}"


def _card_belongs_to_repo(card: dict[str, Any] | None, repo_root: str | Path | None) -> bool:
    """Return True if ``card`` belongs to ``repo_root`` (fail-open when card lacks repo metadata)."""
    if not isinstance(card, dict):
        return False
    norm_target = _normalize_repo_root(repo_root)
    if not norm_target:
        return True
    cw_fn = _f("card_worktree", card_worktree)
    candidates: list[str] = []
    for key in ("repo_root", "workspace_root", "worktree", "cwd"):
        raw = card.get(key)
        if isinstance(raw, str) and raw.strip():
            candidates.append(raw.strip())
    wt = cw_fn(card)
    if isinstance(wt, str) and wt.strip():
        candidates.append(wt.strip())
    if not candidates:
        return True
    return any(_normalize_repo_root(c) == norm_target for c in candidates)


def _write_claim_atomic(claim_path: Path, payload: dict[str, Any]) -> None:
    """Write a per-from_cid rotation claim atomically with unique tmp + WinError 5/32 retry."""
    claim_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = claim_path.with_name(f"{claim_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    try:
        tmp_path.write_bytes(data)
        for attempt in range(5):
            try:
                os.replace(tmp_path, claim_path)
                return
            except OSError as exc:
                if getattr(exc, "winerror", None) not in (5, 32, 33) and not isinstance(exc, PermissionError):
                    raise
                if attempt >= 4:
                    raise
                time.sleep(0.02 * (2**attempt))
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _extract_launched_cid(stdout_text: str) -> str:
    """Parse conversation_id from `fractalpus bus launch-one` JSON stdout."""
    raw = str(stdout_text or "").strip()
    if not raw:
        return ""
    candidates: list[str] = [raw]
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if len(lines) > 1:
        candidates.extend(reversed(lines))
    for chunk in candidates:
        try:
            parsed = json.loads(chunk)
        except Exception:
            continue
        if not isinstance(parsed, dict):
            continue
        for key in ("conversation_id", "cid", "new_cid", "id"):
            val = parsed.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        conv = parsed.get("conversation")
        if isinstance(conv, dict):
            for key in ("id", "conversation_id", "cid"):
                val = conv.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return ""


def _read_transcript_tail_summary(tr_path: Path | None, *, max_items: int = 8, max_chars: int = 1800) -> str:
    """Extract a bounded tail summary of recent transcript records (pure stdlib, fail-open)."""
    if tr_path is None or not tr_path.is_file():
        return ""
    try:
        size = tr_path.stat().st_size
        read_bytes = min(size, 65536)
        with tr_path.open("rb") as fh:
            if size > read_bytes:
                fh.seek(size - read_bytes)
            tail_raw = fh.read(read_bytes).decode("utf-8", errors="replace")
    except OSError:
        return ""

    entries: list[str] = []
    for line in tail_raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            rec = json.loads(stripped)
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        src = str(rec.get("source") or rec.get("role") or "").strip().upper()
        rtype = str(rec.get("type") or "").strip().upper()
        content = rec.get("content") or rec.get("text") or rec.get("message") or ""
        if isinstance(content, list):
            parts = [
                str(item.get("text") or item.get("content") or "")
                for item in content
                if isinstance(item, dict)
            ]
            content = " ".join(p for p in parts if p)
        text = " ".join(str(content).split()).strip()
        if not text:
            continue
        label = f"{src}:{rtype}" if rtype else (src or "EVENT")
        entries.append(f"- [{label}] {text}")
    if not entries:
        return ""
    joined = "\n".join(entries[-max_items:])
    return joined[:max_chars]


class _RotationMixin:
    """4-tier (L0..L3) shift budget evaluation, YELLOW/RED alerting, and autonomic RED rotation."""

    def _resolve_shift_budgets_for_level(self, level: str) -> dict[str, float]:
        norm_lvl = str(level or "").strip().upper() or "L1"
        is_l0 = norm_lvl == "L0"
        defaults: dict[str, float] = {
            "yellow_steps": 200.0 if is_l0 else 180.0,
            "red_steps": 270.0 if is_l0 else 250.0,
            "yellow_turns": 38.0 if is_l0 else 36.0,
            "red_turns": 50.0 if is_l0 else 48.0,
            "yellow_context_pct": 0.55,
            "red_context_pct": 0.70,
            "context_window_tokens": 1_000_000.0,
            "yellow_transcript_mb": 4.0,
            "red_transcript_mb": 8.0,
            "pcp_rotation_compactions": 1.0,
            "red_compactions": 1.0,
        }
        try:
            from fractalpus.config_loader import resolve_shift_budgets

            loaded = resolve_shift_budgets(self.repo_root, level=norm_lvl)
            if isinstance(loaded, dict):
                defaults.update({k: float(v) for k, v in loaded.items() if isinstance(v, (int, float))})
                return defaults
        except Exception:
            pass
        return defaults

    def _read_persisted_shift_state(self, cid: str, card: dict[str, Any]) -> dict[str, Any]:
        """Consolidate ALL per-CID state files monotonically so first-match never masks fresher evidence."""
        clean_cid = str(cid or "").strip()
        if not clean_cid or clean_cid.lower() in ("default", "unknown"):
            return {}
        safe_cid_fn = _f("_safe_inbox_cid", _safe_inbox_cid)
        read_json = _f("_read_json", _read_json)
        candidates: list[Path] = []
        seen_paths: set[str] = set()

        def _add_cand(p: Path) -> None:
            norm = os.path.normcase(str(p))
            if norm not in seen_paths:
                seen_paths.add(norm)
                candidates.append(p)

        for key in ("artifact_dir", "artifactDirectoryPath"):
            raw = card.get(key)
            if isinstance(raw, str) and raw.strip():
                _add_cand(Path(raw.strip()) / "scratch" / ".fractalpus_shift_state.json")
        _add_cand(self.brain_dir / clean_cid / "scratch" / ".fractalpus_shift_state.json")
        _add_cand(Path(tempfile.gettempdir()) / f"fractalpus_shift_state_{safe_cid_fn(clean_cid)}.json")

        zone_rank = {"unknown": -1, "green": 0, "yellow": 1, "red": 2}
        merged: dict[str, Any] = {}
        best_rank = -1
        best_mtime = -1.0
        best_reasons: list[str] = []
        max_steps = 0
        max_compactions = 0
        found_any = False

        for cand in candidates:
            if not cand.is_file():
                continue
            data = read_json(cand, None)
            if not isinstance(data, dict):
                continue
            entry = data.get(clean_cid)
            if not isinstance(entry, dict):
                continue
            found_any = True
            try:
                mtime = cand.stat().st_mtime
            except OSError:
                mtime = 0.0

            def _to_nonneg(v: Any) -> int:
                if isinstance(v, bool):
                    return 0
                if isinstance(v, (int, float)):
                    return max(0, int(v))
                return 0

            max_steps = max(max_steps, _to_nonneg(entry.get("max_steps")))
            max_compactions = max(
                max_compactions,
                _to_nonneg(entry.get("compactions")),
                _to_nonneg(entry.get("max_compactions")),
            )

            entry_zone = "unknown"
            entry_rank = -1
            for zkey in ("level", "last_zone", "zone"):
                zval = str(entry.get(zkey) or "").strip().lower()
                r = zone_rank.get(zval, -1)
                if r > entry_rank:
                    entry_rank = r
                    entry_zone = zval

            raw_reasons = entry.get("last_reasons") or entry.get("reasons")
            entry_reasons = (
                [str(r) for r in raw_reasons if str(r).strip()]
                if isinstance(raw_reasons, list)
                else []
            )
            if entry_rank > best_rank or (entry_rank == best_rank and mtime >= best_mtime):
                best_rank = entry_rank
                best_mtime = mtime
                merged = dict(entry)
                if entry_zone != "unknown":
                    merged["last_zone"] = entry_zone
                    merged["level"] = entry_zone
                if entry_reasons:
                    best_reasons = list(dict.fromkeys(entry_reasons))
            elif entry_rank == best_rank and entry_reasons:
                best_reasons = list(dict.fromkeys(best_reasons + entry_reasons))

        if not found_any:
            return {}
        merged["max_steps"] = max_steps
        merged["compactions"] = max_compactions
        if best_reasons:
            merged["last_reasons"] = best_reasons
        return merged

    def _evaluate_card_zone(
        self,
        cid: str,
        card: dict[str, Any],
    ) -> tuple[str, list[str], int]:
        """Evaluate whether an active shift card (L0..L3) is in GREEN, YELLOW, RED, or UNKNOWN."""
        clean_cid = str(cid or "").strip()
        if not clean_cid or clean_cid.lower() in ("default", "unknown"):
            return "UNKNOWN", ["identity_unavailable"], 0

        # Canonical identity conflict check against card artifact/transcript paths AND resolved transcript path
        resolved_tr = self._resolve_transcript_path(clean_cid, card)
        try:
            from hooks import _hook_envelope as _env_mod

            check_payload: dict[str, Any] = {"conversationId": clean_cid}
            for pk in ("artifactDirectoryPath", "artifact_dir", "transcriptPath", "transcript_path"):
                if isinstance(card.get(pk), str) and str(card.get(pk)).strip():
                    check_payload[pk] = card[pk]
            if isinstance(card.get("transcript"), str) and str(card.get("transcript")).strip():
                ident_t = _env_mod.resolve_canonical_identity(
                    {"conversationId": clean_cid, "transcriptPath": card["transcript"]},
                    allow_session_binding=False,
                )
                if ident_t.status == "conflict":
                    return "UNKNOWN", [f"identity_conflict: {ident_t.reason}"], 0
            if resolved_tr is not None:
                ident_r = _env_mod.resolve_canonical_identity(
                    {"conversationId": clean_cid, "transcriptPath": str(resolved_tr)},
                    allow_session_binding=False,
                )
                if ident_r.status == "conflict":
                    return "UNKNOWN", [f"identity_conflict: {ident_r.reason}"], 0
            ident = _env_mod.resolve_canonical_identity(check_payload, allow_session_binding=False)
            if ident.status == "conflict":
                return "UNKNOWN", [f"identity_conflict: {ident.reason}"], 0
        except Exception:
            pass

        explicit_yellow_reasons: list[str] = []
        has_explicit_zone = False
        for zkey in ("watchdog_zone", "staleness_zone", "zone"):
            raw_z = str(card.get(zkey) or "").strip().upper()
            if raw_z == "RED":
                comp = int(card.get("compactions") or 0) if isinstance(card.get("compactions"), (int, float)) and not isinstance(card.get("compactions"), bool) else 0
                return "RED", [f"{zkey}=RED"], max(0, comp)
            if raw_z == "YELLOW":
                has_explicit_zone = True
                explicit_yellow_reasons.append(f"{zkey}=YELLOW")
            elif raw_z == "GREEN":
                has_explicit_zone = True

        lvl = str(card.get("level") or "").strip().upper() or "L1"
        thresholds = self._resolve_shift_budgets_for_level(lvl)
        persisted = self._read_persisted_shift_state(cid, card)

        red_reasons: list[str] = []
        yellow_reasons: list[str] = list(explicit_yellow_reasons)

        persisted_zones = {
            str(persisted.get("level") or "").strip().lower(),
            str(persisted.get("last_zone") or "").strip().lower(),
            str(persisted.get("zone") or "").strip().lower(),
        }
        prev_reasons = persisted.get("last_reasons") or persisted.get("reasons")
        if "red" in persisted_zones:
            if isinstance(prev_reasons, list) and prev_reasons:
                red_reasons.extend(str(r) for r in prev_reasons if str(r).strip())
            else:
                red_reasons.append("persisted_state=red")
        elif "yellow" in persisted_zones:
            if isinstance(prev_reasons, list) and prev_reasons:
                yellow_reasons.extend(str(r) for r in prev_reasons if str(r).strip())
            else:
                yellow_reasons.append("persisted_state=yellow")

        def _nonneg_int(val: Any) -> int:
            if isinstance(val, bool):
                return 0
            if isinstance(val, (int, float)):
                return max(0, int(val))
            return 0

        eff_steps = max(
            _nonneg_int(card.get("steps") or card.get("initialNumSteps") or card.get("step_count")),
            _nonneg_int(persisted.get("max_steps")),
        )
        compactions = max(
            _nonneg_int(card.get("compactions")),
            _nonneg_int(persisted.get("compactions")),
            _nonneg_int(persisted.get("max_compactions")),
        )
        has_transcript = False
        real_turns = _nonneg_int(card.get("turns") or card.get("real_turns"))
        latest_token_total: float | None = None
        total_text_bytes = 0
        size_mb = 0.0

        tr_path = self._resolve_transcript_path(cid, card)
        if tr_path is not None and tr_path.is_file():
            try:
                st = tr_path.stat()
                has_transcript = True
                size_mb = st.st_size / (1024.0 * 1024.0)
                red_tr_mb = float(thresholds.get("red_transcript_mb", 8.0))
                yellow_tr_mb = float(thresholds.get("yellow_transcript_mb", 4.0))
                if size_mb >= red_tr_mb:
                    red_reasons.append(f"transcript={size_mb:.1f}MB >= {red_tr_mb:.1f}MB")
                elif size_mb >= yellow_tr_mb:
                    yellow_reasons.append(f"transcript={size_mb:.1f}MB >= {yellow_tr_mb:.1f}MB")

                planner_responses = 0
                user_inputs = 0
                tr_compactions = 0
                with tr_path.open("rb") as fh:
                    for raw_bytes in fh:
                        total_text_bytes += len(raw_bytes)
                        line = raw_bytes.decode("utf-8", errors="replace").strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except Exception:
                            continue
                        if not isinstance(rec, dict):
                            continue
                        src = rec.get("source")
                        rtype = rec.get("type")
                        role = rec.get("role")
                        if src == "SYSTEM" and rtype == "CHECKPOINT" and rec.get("status") == "DONE":
                            tr_compactions += 1
                        elif (src == "MODEL" and rtype == "PLANNER_RESPONSE") or role == "assistant":
                            planner_responses += 1
                            in_tok = rec.get("input_tokens")
                            cache_tok = rec.get("cache_read_tokens")
                            out_tok = rec.get("output_tokens")
                            if any(isinstance(v, (int, float)) for v in (in_tok, cache_tok, out_tok)):
                                latest_token_total = sum(
                                    float(v) for v in (in_tok, cache_tok, out_tok) if isinstance(v, (int, float))
                                )
                        elif (src in ("USER", "USER_EXPLICIT") and rtype == "USER_INPUT") or role == "user":
                            user_inputs += 1
                tr_turns = planner_responses if planner_responses > 0 else user_inputs
                real_turns = max(real_turns, tr_turns)
                compactions = max(compactions, tr_compactions)
            except OSError:
                pass

        red_turns = float(thresholds.get("red_turns", 50.0))
        yellow_turns = float(thresholds.get("yellow_turns", 38.0))
        if real_turns >= red_turns:
            red_reasons.append(f"turns={real_turns} >= {int(red_turns)}")
        elif real_turns >= yellow_turns:
            yellow_reasons.append(f"turns={real_turns} >= {int(yellow_turns)}")

        if has_transcript:
            ctx_window = float(thresholds.get("context_window_tokens", 1_000_000.0))
            approx_tokens = latest_token_total if latest_token_total is not None else (total_text_bytes / 4.0)
            ctx_pct = (approx_tokens / ctx_window) if ctx_window > 0 else 0.0
            red_ctx = float(thresholds.get("red_context_pct", 0.70))
            yellow_ctx = float(thresholds.get("yellow_context_pct", 0.55))
            if ctx_pct >= red_ctx:
                red_reasons.append(f"context={ctx_pct * 100:.0f}% >= {red_ctx * 100:.0f}%")
            elif ctx_pct >= yellow_ctx:
                yellow_reasons.append(f"context={ctx_pct * 100:.0f}% >= {yellow_ctx * 100:.0f}%")

        # Honor configured step thresholds directly with ZERO hidden 360/400 clamps.
        eff_red_steps = float(thresholds.get("red_steps", 270.0))
        eff_yellow_steps = float(thresholds.get("yellow_steps", 200.0))
        if eff_steps >= eff_red_steps:
            red_reasons.append(f"steps={eff_steps} >= {int(eff_red_steps)}")
        elif eff_steps >= eff_yellow_steps:
            yellow_reasons.append(f"steps={eff_steps} >= {int(eff_yellow_steps)}")

        red_compactions = float(thresholds.get("red_compactions", 1.0))
        pcp_compactions = float(thresholds.get("pcp_rotation_compactions", 1.0))
        if compactions >= red_compactions:
            red_reasons.append(f"compactions={compactions} >= {int(red_compactions)}")
        elif lvl in ("L0", "L1") and compactions >= pcp_compactions:
            red_reasons.append(f"compactions={compactions} >= {int(pcp_compactions)}")

        if red_reasons:
            deduped = list(dict.fromkeys(red_reasons))
            return "RED", deduped, compactions
        if yellow_reasons:
            deduped = list(dict.fromkeys(yellow_reasons))
            return "YELLOW", deduped, compactions
        has_any_telemetry = (
            has_transcript
            or eff_steps > 0
            or real_turns > 0
            or compactions > 0
            or bool(persisted)
            or has_explicit_zone
        )
        if not has_any_telemetry:
            return "UNKNOWN", ["telemetry_unavailable"], compactions
        return "GREEN", [], compactions

    def _evaluate_card_red_zone(
        self,
        cid: str,
        card: dict[str, Any],
    ) -> tuple[str, list[str]]:
        """Backward-compatible RED-zone evaluator returning ``('RED', reasons)`` or ``('GREEN', [])``."""
        zone, reasons, _ = self._evaluate_card_zone(cid, card)
        if zone == "RED":
            return "RED", reasons
        return "GREEN", []

    def _deliver_urgent_handoff_alert(
        self,
        recipient_cid: str,
        alert_payload: dict[str, Any],
        *,
        sender_cid: str,
        now: float,
    ) -> str:
        """Deliver an URGENT HANDOFF envelope to ``recipient_cid`` via live Comms v2 / durable inbox."""
        safe_cid_fn = _f("_safe_inbox_cid", _safe_inbox_cid)
        zone = str(alert_payload.get("watchdog_zone") or "RED").strip().upper()
        if zone == "YELLOW":
            msg_text = (
                f"[YELLOW PRE-COMPACTION ROTATION TRIGGER] Shift {alert_payload['cid']} ({alert_payload['level']}) "
                f"reached YELLOW pre-compaction threshold ({', '.join(alert_payload['reasons'])}). "
                "Finish your current atomic step and rotate cleanly via /shift-handoff BEFORE hitting 400K/500K tokens."
            )
            env_prefix = "yellow-rot"
        else:
            msg_text = (
                f"[RED-ZONE ROTATION ALERT] Shift {alert_payload['cid']} ({alert_payload['level']}) "
                f"is in RED ({', '.join(alert_payload['reasons'])}). "
                "Invoke /shift-handoff and rotate cleanly to Shift N+1."
            )
            env_prefix = "red-rot"
        ops_dir = self.repo_root / ".ops"
        env_id = f"{env_prefix}-{safe_cid_fn(sender_cid)}-{safe_cid_fn(recipient_cid)}-{now}"
        message = {
            "to": recipient_cid,
            "kind": "HANDOFF",
            "priority": "URGENT",
            "message": msg_text,
            "payload": alert_payload,
            "sender_cid": sender_cid,
            "sender_role": "heartbeat_supervisor",
            "idempotency_key": env_id,
        }
        try:
            from fractalpus.bus_cells.cs_transport_cell import load_fresh_cs_endpoint

            if not os.environ.get("PYTEST_CURRENT_TEST"):
                f_addr, f_csrf = load_fresh_cs_endpoint(ops_dir=ops_dir)
                if f_addr and f_csrf:
                    os.environ["ANTIGRAVITY_LS_ADDRESS"] = f_addr
                    os.environ["ANTIGRAVITY_CSRF_TOKEN"] = f_csrf
        except Exception:
            pass
        try:
            from fractalpus.comms.router import send_comms_message

            res = send_comms_message(
                **message,
                ops_dir=ops_dir,
                shifts_dirs=[self.shifts_dir] if self.shifts_dir is not None else None,
            )
            if res.get("pushed_count", 0) or res.get("spooled_count", 0):
                return "comms_v2"
        except Exception:
            pass

        from fractalpus.comms.directory import spool_to_inbox
        from fractalpus.comms.envelope import make_envelope

        spool_to_inbox(recipient_cid, make_envelope(**message), ops_dir=ops_dir)
        return "inbox_jsonl_fallback"

    def _resolve_l0_successor_model(self) -> str:
        """Resolve configured default L0 model (default ``gemini-4-neon-xhigh``)."""
        try:
            from fractalpus import config_loader as cl

            resolved = str(cl.resolve_model("l0", cwd=self.repo_root) or "").strip()
            if resolved:
                return resolved
        except Exception:
            pass
        return "gemini-4-neon-xhigh"

    def _next_rotated_slot(self, card: dict[str, Any], cid: str, lvl: str) -> str:
        safe_cid_fn = _f("_safe_inbox_cid", _safe_inbox_cid)
        raw_slot = str(card.get("slot") or "").strip()
        if raw_slot:
            m = _SLOT_SHIFT_NUM_RE.match(raw_slot)
            if m:
                prefix, sep, num_s = m.groups()
                return f"{prefix}{sep}{int(num_s) + 1}"
            return f"{raw_slot}_rot"
        return f"{lvl.lower()}_{safe_cid_fn(cid)[:12]}_rot"

    def _synthesize_auto_handoff(
        self,
        cid: str,
        card: dict[str, Any],
        *,
        lvl: str,
        reasons: list[str],
        compactions: int,
        now: float,
    ) -> tuple[Path, Path, dict[str, Any]]:
        """Synthesize lossless SHIFT_HANDOFF.md + SHIFT_HANDOFF.json for autonomic RED rotation."""
        safe_cid_fn = _f("_safe_inbox_cid", _safe_inbox_cid)
        write_atomic = _f("_write_json_atomic", _write_json_atomic)
        utc_iso = _f("_utc_iso", _utc_iso)
        cw_fn = _f("card_worktree", card_worktree)

        ops_dir = self.repo_root / ".ops"
        reap_orphaned_staleness_locks(ops_dir)
        handoff_dir = ops_dir / "shifts" / f"auto_handoff_{safe_cid_fn(cid)}"
        handoff_dir.mkdir(parents=True, exist_ok=True)
        handoff_md_path = handoff_dir / "SHIFT_HANDOFF.md"
        handoff_json_path = handoff_dir / "SHIFT_HANDOFF.json"

        role = str(card.get("role") or card.get("pcp_role") or ("coordinator" if lvl == "L0" else "builder")).strip()
        slot = str(card.get("slot") or "").strip()
        workspace_root = str(
            cw_fn(card) or card.get("workspace_root") or card.get("repo_root") or self.repo_root
        ).strip()
        epic_issue = str(card.get("epic_issue") or card.get("epic") or "").strip()
        ticket_issue = str(card.get("ticket_issue") or card.get("issue") or "").strip()
        parent_cid = str(card.get("parent_cid") or card.get("parent_conversation_id") or "").strip()
        owned_globs = [str(g) for g in (card.get("owned_globs") or []) if isinstance(g, str) and g.strip()]

        tr_path = self._resolve_transcript_path(cid, card)
        transcript_tail = _read_transcript_tail_summary(tr_path)

        current_md_excerpt = ""
        current_md_path = ops_dir / "CURRENT.md"
        if current_md_path.is_file():
            try:
                current_md_excerpt = current_md_path.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                pass

        mission_data: dict[str, Any] = {}
        mission_path = ops_dir / "MISSION.json"
        if mission_path.is_file():
            loaded_m = _f("_read_json", _read_json)(mission_path, None)
            if isinstance(loaded_m, dict):
                mission_data = loaded_m

        goal_directive = ""
        if str(mission_data.get("status") or "").strip().lower() == "active":
            goal_directive = str(
                mission_data.get("stop_condition")
                or mission_data.get("goal")
                or mission_data.get("title")
                or ""
            ).strip()
        goal_directive = " ".join(goal_directive.split()) or (
            "Continue active Fractalpus mission seamlessly from autonomic RED pre-compaction shift handoff."
        )

        # Collect live Board & Autopilot health (lazy import with minimal fallback).
        board_audit: dict[str, Any] = {}
        autopilot_health: dict[str, Any] = {}
        try:
            from fractalpus.supervisor.lifecycle import collect_board_and_autopilot_health

            health_snapshot = collect_board_and_autopilot_health(ops_dir)
            if isinstance(health_snapshot, dict):
                if isinstance(health_snapshot.get("board_audit"), dict):
                    board_audit = dict(health_snapshot["board_audit"])
                ap_snap = health_snapshot.get("autopilot") or health_snapshot.get("autopilot_health")
                if isinstance(ap_snap, dict):
                    autopilot_health = dict(ap_snap)
        except Exception:
            read_json = _f("_read_json", _read_json)
            ba_path = ops_dir / "board_audit_cache.json"
            if ba_path.is_file():
                ba_raw = read_json(ba_path, None)
                if isinstance(ba_raw, dict):
                    try:
                        age_sec = max(0.0, now - ba_path.stat().st_mtime)
                    except OSError:
                        age_sec = -1.0
                    board_audit = {
                        "stale_in_progress": ba_raw.get("stale_in_progress", 0),
                        "starved_mega_epics": ba_raw.get("starved_mega_epics", 0),
                        "total_findings": ba_raw.get("total_findings", 0),
                        "cache_age_sec": round(age_sec, 1) if age_sec >= 0 else None,
                        "fresh": bool(0.0 <= age_sec <= 900.0) if age_sec >= 0 else False,
                    }
            ap_path = ops_dir / "autopilot_status.json"
            if ap_path.is_file():
                ap_raw = read_json(ap_path, None)
                if isinstance(ap_raw, dict):
                    autopilot_health = {
                        "running": bool(ap_raw.get("running", False)),
                        "pid": ap_raw.get("pid"),
                        "subsystems": ap_raw.get("subsystems", {}),
                    }

        # Route through full_session_handoff_organ first (via importlib so monkeypatches work).
        organ_md = ""
        organ_payload: dict[str, Any] = {}
        organ_used = False
        organ_degraded = False
        try:
            _organ = importlib.import_module("fractalpus.consolidation.full_session_handoff_organ")
            _fn = _organ.synthesize_lossless_shift_handoff
            _res = _fn(outgoing_cid=cid, output_dir=handoff_dir, repo_root=self.repo_root)
            if isinstance(_res, dict):
                organ_md = str(
                    _res.get("handoff_markdown")
                    or _res.get("markdown")
                    or _res.get("handoff_md")
                    or _res.get("SHIFT_HANDOFF_MD")
                    or ""
                )
                raw_p = _res.get("handoff_payload") or _res.get("handoff_json") or _res.get("capsule")
                if isinstance(raw_p, dict):
                    organ_payload = dict(raw_p)
                organ_degraded = bool(_res.get("degraded", False))
                if organ_md:
                    organ_used = True
            elif isinstance(_res, str) and _res.strip():
                organ_md = _res
                organ_used = True
        except Exception:
            organ_used = False
            organ_degraded = True

        handoff_payload: dict[str, Any] = {
            **organ_payload,
            "schema_version": "1.0",
            "source": "full_session_handoff_organ" if organ_used else "autonomic_heartbeat_rotation",
            "degraded": organ_degraded if organ_used else True,
            "from_cid": cid,
            "level": lvl,
            "role": role,
            "slot": slot,
            "next_slot": self._next_rotated_slot(card, cid, lvl),
            "workspace_root": workspace_root,
            "epic_issue": epic_issue,
            "ticket_issue": ticket_issue,
            "parent_cid": parent_cid,
            "owned_globs": owned_globs,
            "trigger_zone": "RED",
            "trigger_reasons": list(reasons),
            "compactions": compactions,
            "created_utc": utc_iso(now),
            "mission_active": str(mission_data.get("status") or "").strip().lower() == "active",
            "l0_model": self._resolve_l0_successor_model() if lvl == "L0" else "",
            "transcript_tail": transcript_tail,
            "board_audit": board_audit,
            "autopilot_health": autopilot_health,
        }
        try:
            from fractalpus.consolidation.full_session_handoff_organ import (
                cap_handoff_json_payload,
                cap_handoff_markdown,
            )

            handoff_payload = cap_handoff_json_payload(
                handoff_payload, max_bytes=MAX_HANDOFF_JSON_BYTES
            )
        except Exception:
            cap_handoff_markdown = None
        write_atomic(handoff_json_path, handoff_payload)

        ap_running = autopilot_health.get("running", "unknown")
        ap_pid = autopilot_health.get("pid") or "none"
        ap_subsystems = autopilot_health.get("active_subsystems") or autopilot_health.get("subsystems")
        if isinstance(ap_subsystems, dict):
            ap_sub_str = ", ".join(f"{k}={v}" for k, v in sorted(ap_subsystems.items())) or "none"
        elif isinstance(ap_subsystems, list):
            ap_sub_str = ", ".join(str(x) for x in ap_subsystems) or "none"
        else:
            ap_sub_str = str(ap_subsystems) if ap_subsystems else "none"
        ba_age = board_audit.get("age_seconds")
        if ba_age is None:
            ba_age = board_audit.get("cache_age_sec")
        ba_age_str = f"{ba_age}s" if ba_age is not None else "unknown"
        if "present" in board_audit and "stale" in board_audit:
            ba_fresh = "fresh" if (board_audit.get("present") and not board_audit.get("stale")) else "stale/missing"
        else:
            ba_fresh = "fresh" if board_audit.get("fresh") else "stale/missing"

        line_1 = (
            f"{format_slash_command('goal')} {goal_directive}"
            if lvl == "L0"
            else format_slash_command("swarm")
        )
        md_lines: list[str] = [
            line_1,
            "",
            f"# Autonomic RED Shift Handoff ({lvl} / {role})",
            "",
            f"- **From CID:** `{cid}`",
            f"- **Level / Role:** `{lvl}` / `{role}`",
            f"- **Previous Slot:** `{slot or 'unnamed'}`",
            f"- **Workspace Root:** `{workspace_root}`",
            f"- **Parent CID:** `{parent_cid or 'none'}`",
            f"- **Epic / Issue:** `{epic_issue or 'none'}` / `{ticket_issue or 'none'}`",
            f"- **Owned Globs:** `{', '.join(owned_globs) if owned_globs else 'none'}`",
            f"- **Trigger:** RED ({', '.join(reasons)}; compactions={compactions})",
            f"- **Structured Handoff:** `{handoff_json_path}`",
            "",
            "## Board & Autopilot Health",
            f"- **Board Audit:** `stale_in_progress={board_audit.get('stale_in_progress', 'n/a')}`, "
            f"`starved_mega_epics={board_audit.get('starved_mega_epics', 'n/a')}`, "
            f"`total_findings={board_audit.get('total_findings', 'n/a')}` "
            f"(cache age: `{ba_age_str}`, `{ba_fresh}`)",
            f"- **Autopilot:** `running={ap_running}`, `pid={ap_pid}`, `subsystems={ap_sub_str}`",
            "",
            "## Immediate Resume Protocol",
            "1. Read `.ops/CURRENT.md`, `.ops/MISSION.json`, and this handoff packet.",
            "2. Resume in-flight work seamlessly without duplicating already-completed commits or PRs.",
            "3. Use lights-out `fractalpus autopilot` (`heartbeat`, `release_train`, `ci_triage`) rather than spawning manual multi-CoS merge-babysitter farms.",
        ]
        if lvl == "L0":
            md_lines.append("4. Verify `@l0` binding in `.ops/bus_directory.json` and check active children.")
        elif parent_cid:
            md_lines.append(
                f"4. Send `[HANDOFF_ACK]` to parent `{parent_cid}` once orientation is complete."
            )
        if organ_used and organ_md:
            md_lines.extend(["", "## Lossless Shift Handoff Capsule", organ_md.strip()])
        if transcript_tail:
            md_lines.extend(["", "## Recent Transcript Tail", transcript_tail])
        if current_md_excerpt:
            md_lines.extend(["", "## `.ops/CURRENT.md` Snapshot", current_md_excerpt])

        md_text = "\n".join(md_lines) + "\n"
        if cap_handoff_markdown is not None:
            md_text = cap_handoff_markdown(md_text, max_bytes=MAX_HANDOFF_MD_BYTES)
        tmp_md = handoff_md_path.with_suffix(".md.tmp")
        tmp_md.write_text(md_text, encoding="utf-8")
        tmp_md.replace(handoff_md_path)
        return handoff_md_path, handoff_json_path, handoff_payload

    def _rebind_bus_directory_after_rotation(
        self,
        old_cid: str,
        new_cid: str,
        *,
        lvl: str,
        role: str,
        slot: str,
        parent_cid: str,
        ops_dir: Path,
    ) -> list[str]:
        """Rebind `@l0` and any matching active logical directory handles from `old_cid` to `new_cid` (never spawning CoS farms)."""
        rebound: list[str] = []
        try:
            from fractalpus.comms.directory import load_directory, rebind_logical_role, register_entry

            directory = load_directory(ops_dir)
            entries = directory.get("entries") if isinstance(directory, dict) else {}
            matching_keys: list[str] = []
            if isinstance(entries, dict):
                for rk, entry in entries.items():
                    if isinstance(entry, dict) and str(entry.get("conversation_id") or "").strip() == old_cid:
                        matching_keys.append(str(rk))
            if lvl == "L0" and "@l0" not in matching_keys:
                matching_keys.insert(0, "@l0")
            for rk in matching_keys:
                if isinstance(entries, dict) and rk in entries:
                    rebind_logical_role(rk, new_cid, old_cid=old_cid, ops_dir=ops_dir)
                else:
                    register_entry(
                        rk,
                        new_cid,
                        slot=slot,
                        role=role,
                        level=lvl,
                        parent_cid=parent_cid,
                        ops_dir=ops_dir,
                    )
                rebound.append(rk)
        except Exception:
            pass
        return rebound

    def _patch_old_card_successor(self, card: dict[str, Any], new_cid: str, now: float) -> None:
        raw_path = card.get("_card_path")
        if not raw_path:
            return
        card_path = Path(str(raw_path))
        if not card_path.is_file():
            return
        read_json = _f("_read_json", _read_json)
        write_atomic = _f("_write_json_atomic", _write_json_atomic)
        utc_iso = _f("_utc_iso", _utc_iso)
        data = read_json(card_path, None)
        if not isinstance(data, dict):
            return
        data["successor_cid"] = new_cid
        data["auto_rotated_to_cid"] = new_cid
        data["auto_rotated_utc"] = utc_iso(now)
        try:
            write_atomic(card_path, data)
        except Exception:
            pass

    def _is_cid_in_bus_directory_previous_cids(self, cid: str) -> bool:
        """Return True if ``cid`` already appears in any ``entries.*.previous_cids`` in bus_directory.json.

        Fail-open on missing, unreadable, or corrupt JSON so supervisor ticks never crash.
        """
        norm_cid = str(cid or "").strip().lower()
        if not norm_cid:
            return False
        read_json = _f("_read_json", _read_json)
        candidate_ops_dirs: list[Path] = []
        configured_ops = getattr(self, "ops_dir", None)
        if configured_ops:
            candidate_ops_dirs.append(Path(configured_ops))
        repo_ops = self.repo_root / ".ops"
        if repo_ops not in candidate_ops_dirs:
            candidate_ops_dirs.append(repo_ops)

        for ops_dir in candidate_ops_dirs:
            dir_path = ops_dir / "bus_directory.json"
            if not dir_path.is_file():
                continue
            try:
                data = read_json(dir_path, None)
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            entries = data.get("entries")
            if not isinstance(entries, dict):
                continue
            for entry in entries.values():
                if not isinstance(entry, dict):
                    continue
                prev = entry.get("previous_cids")
                if not isinstance(prev, list):
                    continue
                for prev_cid in prev:
                    if isinstance(prev_cid, str) and prev_cid.strip().lower() == norm_cid:
                        return True
        return False

    def _find_active_rotation_successor(
        self,
        cid: str,
        card: dict[str, Any],
        *,
        lvl: str,
        all_cards_by_cid: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[str, str] | None:
        """Return ``(successor_cid, source)`` if an active successor already exists for ``cid``.

        Prevents duplicate-L0 / duplicate-shift races when a manual or concurrent rotation
        has already spawned a successor or rebound ``@l0`` in ``bus_directory.json``.
        """
        norm_cid = str(cid or "").strip().lower()
        if not norm_cid:
            return None
        cards_map = (
            all_cards_by_cid
            if all_cards_by_cid is not None
            else self._load_all_shift_cards_by_cid()
        )
        norm_lvl = str(lvl or "").strip().upper()
        card_role = str(card.get("role") or card.get("pcp_role") or "").strip().lower()
        target_slot = self._next_rotated_slot(card, cid, norm_lvl).strip().lower()

        for other_cid, other_card in cards_map.items():
            if not other_cid or other_cid.strip().lower() == norm_cid:
                continue
            if self._is_entry_completed_or_inactive(other_card):
                continue
            if not _card_belongs_to_repo(other_card, self.repo_root):
                continue
            other_lvl = str(other_card.get("level") or "").strip().upper()
            if other_lvl != norm_lvl:
                continue
            other_role = str(
                other_card.get("role") or other_card.get("pcp_role") or ""
            ).strip().lower()
            role_matches = (
                norm_lvl == "L0"
                or not card_role
                or not other_role
                or other_role == card_role
            )
            if not role_matches:
                continue
            linked_parents = (
                other_card.get("parent_cid"),
                other_card.get("parent_conversation_id"),
                other_card.get("rotated_from"),
                other_card.get("from_cid"),
                other_card.get("predecessor_cid"),
            )
            if any(
                isinstance(p, str) and p.strip().lower() == norm_cid
                for p in linked_parents
            ):
                return other_cid, "active_successor_card"
            other_slot = str(other_card.get("slot") or "").strip().lower()
            if target_slot and other_slot and other_slot == target_slot:
                return other_cid, "active_target_slot_successor"

        if norm_lvl == "L0":
            read_json = _f("_read_json", _read_json)
            candidate_ops_dirs: list[Path] = []
            configured_ops = getattr(self, "ops_dir", None)
            if configured_ops:
                candidate_ops_dirs.append(Path(configured_ops))
            repo_ops = self.repo_root / ".ops"
            if repo_ops not in candidate_ops_dirs:
                candidate_ops_dirs.append(repo_ops)
            for ops_dir in candidate_ops_dirs:
                dir_path = ops_dir / "bus_directory.json"
                if not dir_path.is_file():
                    continue
                try:
                    data = read_json(dir_path, None)
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                entries = data.get("entries")
                if not isinstance(entries, dict):
                    continue
                l0_entry = entries.get("@l0")
                if not isinstance(l0_entry, dict):
                    continue
                l0_cid = str(l0_entry.get("conversation_id") or "").strip()
                if not l0_cid or l0_cid.lower() == norm_cid:
                    continue
                l0_card = cards_map.get(l0_cid)
                if l0_card is not None and (
                    self._is_entry_completed_or_inactive(l0_card)
                    or not _card_belongs_to_repo(l0_card, self.repo_root)
                ):
                    continue
                return l0_cid, "bus_directory_l0_rebound"

        return None

    def _auto_execute_red_shift_rotation(
        self,
        cid: str,
        card: dict[str, Any],
        *,
        lvl: str,
        reasons: list[str],
        compactions: int,
        lane_state: dict[str, Any],
        state: dict[str, Any],
        now: float,
        all_cards_by_cid: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Autonomically execute lossless RED shift rotation for any tier (L0..L3), idempotently."""
        write_atomic = _f("_write_json_atomic", _write_json_atomic)
        read_json = _f("_read_json", _read_json)
        retry_cooldown = float(
            _f("AUTO_ROTATION_RETRY_COOLDOWN_SEC", AUTO_ROTATION_RETRY_COOLDOWN_SEC)
        )

        # Idempotent guard: NEVER double-rotate a CID.
        if lane_state.get("auto_rotated_to_cid") or card.get("successor_cid") or card.get("auto_rotated_to_cid"):
            return None
        if self._is_entry_completed_or_inactive(card):
            return None
        if self._is_cid_in_bus_directory_previous_cids(cid):
            return None

        # Race guard: skip if an active successor card already exists or @l0 already points elsewhere.
        existing_successor = self._find_active_rotation_successor(
            cid,
            card,
            lvl=lvl,
            all_cards_by_cid=all_cards_by_cid,
        )
        if existing_successor is not None:
            existing_cid, match_source = existing_successor
            role = str(
                card.get("role") or card.get("pcp_role") or ("coordinator" if lvl == "L0" else "builder")
            ).strip()
            already_recorded = lane_state.get("rotation_already_in_progress_cid") == existing_cid
            if not self.dry_run and not already_recorded:
                lane_state["rotation_already_in_progress_cid"] = existing_cid
                lane_state["rotation_already_in_progress_at"] = now
                write_atomic(self.state_path, state)
            if already_recorded and not self.dry_run:
                return None
            skip_event: dict[str, Any] = {
                "action": "skip_autonomic_red_shift_rotation",
                "reason": "rotation_already_in_progress",
                "match_source": match_source,
                "cid": cid,
                "existing_successor_cid": existing_cid,
                "level": lvl,
                "role": role,
                "dry_run": self.dry_run,
            }
            self._emit(skip_event)
            return skip_event

        last_attempt = lane_state.get("last_auto_rotation_attempt_at")
        if isinstance(last_attempt, (int, float)) and (now - float(last_attempt)) < retry_cooldown:
            return None

        # Re-read card from disk to avoid rotating a lane that already retired or rotated.
        raw_card_path = card.get("_card_path")
        if raw_card_path:
            fresh = read_json(Path(str(raw_card_path)), None)
            if isinstance(fresh, dict):
                if (
                    self._is_entry_completed_or_inactive(fresh)
                    or fresh.get("successor_cid")
                    or fresh.get("auto_rotated_to_cid")
                ):
                    return None

        next_slot = self._next_rotated_slot(card, cid, lvl)
        role = str(card.get("role") or card.get("pcp_role") or ("coordinator" if lvl == "L0" else "builder")).strip()
        cw_fn = _f("card_worktree", card_worktree)
        workspace_root = str(
            cw_fn(card) or card.get("workspace_root") or card.get("repo_root") or self.repo_root
        ).strip()
        epic_issue = str(card.get("epic_issue") or card.get("epic") or "").strip()
        ticket_issue = str(card.get("ticket_issue") or card.get("issue") or "").strip()
        parent_cid = str(card.get("parent_cid") or card.get("parent_conversation_id") or "").strip()
        owned_globs = [str(g) for g in (card.get("owned_globs") or []) if isinstance(g, str) and g.strip()]

        if self.dry_run:
            event: dict[str, Any] = {
                "action": "autonomic_red_shift_rotation",
                "cid": cid,
                "new_cid": "",
                "level": lvl,
                "role": role,
                "next_slot": next_slot,
                "reasons": list(reasons),
                "compactions": compactions,
                "dry_run": True,
                "would_rotate": True,
            }
            self._emit(event)
            return event

        assert self.state_path is not None
        assert self.subprocess_runner is not None
        ops_dir = self.repo_root / ".ops"

        # Fail-closed guard: NEVER spawn live Antigravity conversations under pytest
        # when using the real default subprocess runner (prevents test leakage into
        # the host Antigravity sidebar). Tests must inject a fake `subprocess_runner`
        # (or explicitly opt in via FRACTALPUS_ALLOW_PYTEST_LIVE_ROTATION=1).
        is_default_runner = (
            getattr(self.subprocess_runner, "__func__", None)
            is getattr(type(self), "_default_run_cmd", None)
        )
        allow_pytest_live = os.environ.get("FRACTALPUS_ALLOW_PYTEST_LIVE_ROTATION", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        if os.environ.get("PYTEST_CURRENT_TEST") and is_default_runner and not allow_pytest_live:
            return None

        # Honor RAM/CPU/429 spawn backpressure before claiming lock or spawning replacement.
        gov_obj = getattr(self, "governor", None)
        if gov_obj is not None and callable(getattr(gov_obj, "evaluate", None)):
            try:
                gov_snap = gov_obj.evaluate()
            except Exception:
                gov_snap = None
            if isinstance(gov_snap, dict) and not bool(gov_snap.get("can_spawn", True)):
                role_d = str(
                    card.get("role")
                    or card.get("pcp_role")
                    or ("coordinator" if lvl == "L0" else "builder")
                ).strip()
                defer_event: dict[str, Any] = {
                    "action": "defer_autonomic_red_shift_rotation_governor",
                    "cid": cid,
                    "level": lvl,
                    "role": role_d,
                    "reason": str(gov_snap.get("reason") or "ram_below_headroom"),
                    "governor": dict(gov_snap),
                    "dry_run": self.dry_run,
                }
                self._emit(defer_event)
                return defer_event

        # Mark attempt timestamp atomically before spawning so concurrent ticks never double-spawn.
        sf_key = _rotation_single_flight_key(workspace_root, cid, next_slot)
        claim_dir = ops_dir / "autopilot" / "rotation_locks"
        claim_dir.mkdir(parents=True, exist_ok=True)
        claim_path = claim_dir / f"{sf_key}.claim.json"
        lock_path = claim_dir / f"{sf_key}.lock"
        claim_acquired = False
        with file_lock(lock_path, timeout_s=5.0):
            existing_claim = read_json(claim_path, None) if claim_path.is_file() else None
            if isinstance(existing_claim, dict):
                c_status = str(existing_claim.get("status") or "").strip().lower()
                c_started = existing_claim.get("started_at")
                c_age = (
                    max(0.0, now - float(c_started))
                    if isinstance(c_started, (int, float))
                    else 0.0
                )
                c_new_cid = str(existing_claim.get("new_cid") or "").strip()
                if c_status == "completed" and c_new_cid:
                    skip_ev: dict[str, Any] = {
                        "action": "skip_autonomic_red_shift_rotation",
                        "reason": "rotation_claim_completed",
                        "cid": cid,
                        "existing_successor_cid": c_new_cid,
                        "level": lvl,
                        "role": role,
                        "dry_run": self.dry_run,
                    }
                    self._emit(skip_ev)
                    return skip_ev
                if c_status in ("in_progress", "dispatched") and c_age < max(retry_cooldown, 300.0):
                    skip_ev = {
                        "action": "skip_autonomic_red_shift_rotation",
                        "reason": "rotation_lock_held",
                        "cid": cid,
                        "level": lvl,
                        "role": role,
                        "claim_status": c_status,
                        "dry_run": self.dry_run,
                    }
                    self._emit(skip_ev)
                    return skip_ev
                if c_status == "failed" and c_age < retry_cooldown:
                    skip_ev = {
                        "action": "skip_autonomic_red_shift_rotation",
                        "reason": "rotation_retry_cooldown",
                        "cid": cid,
                        "level": lvl,
                        "role": role,
                        "dry_run": self.dry_run,
                    }
                    self._emit(skip_ev)
                    return skip_ev
                # Stale failed/abandoned claim eligible for reclaim.
                try:
                    claim_path.unlink(missing_ok=True)
                except OSError:
                    pass
            try:
                claim_fd = os.open(str(claim_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                skip_ev = {
                    "action": "skip_autonomic_red_shift_rotation",
                    "reason": "rotation_lock_held",
                    "cid": cid,
                    "level": lvl,
                    "role": role,
                    "dry_run": self.dry_run,
                }
                self._emit(skip_ev)
                return skip_ev
            with os.fdopen(claim_fd, "w", encoding="utf-8") as cf:
                json.dump(
                    {
                        "from_cid": cid,
                        "single_flight_key": sf_key,
                        "repo_root": workspace_root,
                        "pid": os.getpid(),
                        "status": "in_progress",
                        "started_at": now,
                        "level": lvl,
                        "role": role,
                        "next_slot": next_slot,
                    },
                    cf,
                )
            claim_acquired = True

        def _update_claim(payload: dict[str, Any]) -> None:
            if not claim_acquired:
                return
            with file_lock(lock_path, timeout_s=5.0):
                _write_claim_atomic(claim_path, payload)

        lane_state["last_auto_rotation_attempt_at"] = now
        write_atomic(self.state_path, state)

        handoff_md_path, handoff_json_path, _handoff_data = self._synthesize_auto_handoff(
            cid,
            card,
            lvl=lvl,
            reasons=reasons,
            compactions=compactions,
            now=now,
        )

        orig_title = str(card.get("title") or "").strip()
        base_title = re.sub(r"^\[(?:L[0-3]|AUTO-ROTATE)\]\s*", "", orig_title, flags=re.IGNORECASE).strip()
        new_title = f"[{lvl}] {base_title or next_slot} (Auto-Rotated)"

        launch_cmd: list[str] = [
            "fractalpus",
            "bus",
            "launch-one",
            "--slot",
            next_slot,
            "--title",
            new_title,
            "--level",
            lvl,
            "--role",
            role,
            "--brief-file",
            str(handoff_md_path),
            "--handoff-file",
            str(handoff_json_path),
            "--repo-root",
            workspace_root,
        ]
        if self.shifts_dir is not None:
            launch_cmd.extend(["--shifts-dir", str(self.shifts_dir)])
        if lvl == "L0":
            l0_model = self._resolve_l0_successor_model()
            launch_cmd.extend(
                [
                    "--parent-cid",
                    cid,
                    "--model",
                    l0_model,
                    "--allow-l0-model",
                    "--goal",
                    "--no-gh-issue",
                ]
            )
        else:
            launch_cmd.append("--auto-role-layer")
            effective_parent_cid = parent_cid
            if effective_parent_cid and isinstance(all_cards_by_cid, dict):
                parent_card = all_cards_by_cid.get(effective_parent_cid)
                if parent_card is not None and not _card_belongs_to_repo(parent_card, workspace_root):
                    effective_parent_cid = str(
                        resolve_repo_scoped_parent_cid(workspace_root, shifts_dir=self.shifts_dir) or ""
                    ).strip()
            if effective_parent_cid and effective_parent_cid != cid:
                launch_cmd.extend(["--parent-cid", effective_parent_cid])
            if epic_issue and ticket_issue:
                launch_cmd.extend(["--epic", epic_issue, "--issue", ticket_issue])
            elif ticket_issue:
                launch_cmd.extend(["--standalone-issue", ticket_issue])
            elif epic_issue:
                launch_cmd.extend(["--parent-issue", epic_issue])
            else:
                launch_cmd.append("--no-gh-issue")
        for g in owned_globs:
            launch_cmd.extend(["--owned-glob", g])
        if owned_globs:
            launch_cmd.append("--allow-glob-overlap")

        # Non-blocking detached launch when using the real default runner so
        # heartbeat ticks never block for 30s+ waiting on bus launch-one.
        if is_default_runner:
            import subprocess as _sub
            from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

            launch_env = dict(os.environ)
            for _env_key in (
                "ANTIGRAVITY_CONVERSATION_ID",
                "FRACTALPUS_CONVERSATION_ID",
                "FRACTALPUS_PARENT_CID",
            ):
                launch_env.pop(_env_key, None)
            launch_env["FRACTALPUS_REPO_ROOT"] = workspace_root

            try:
                proc = _sub.Popen(
                    launch_cmd,
                    cwd=str(self.repo_root),
                    env=launch_env,
                    stdin=_sub.DEVNULL,
                    stdout=_sub.DEVNULL,
                    stderr=_sub.DEVNULL,
                    **windows_silent_subprocess_kwargs(),
                )
                _update_claim(
                    {
                        "from_cid": cid,
                        "single_flight_key": sf_key,
                        "repo_root": workspace_root,
                        "pid": proc.pid,
                        "status": "dispatched",
                        "started_at": now,
                        "level": lvl,
                        "role": role,
                        "next_slot": next_slot,
                    }
                )
                detached_event: dict[str, Any] = {
                    "action": "autonomic_red_shift_rotation_dispatched",
                    "cid": cid,
                    "level": lvl,
                    "role": role,
                    "next_slot": next_slot,
                    "reasons": list(reasons),
                    "compactions": compactions,
                    "handoff_md": str(handoff_md_path),
                    "handoff_json": str(handoff_json_path),
                    "detached": True,
                    "pid": proc.pid,
                    "dry_run": False,
                }
                self._emit(detached_event)
                return detached_event
            except Exception as exc:
                lane_state["last_auto_rotation_error"] = f"{type(exc).__name__}: {exc}"
                write_atomic(self.state_path, state)
                _update_claim(
                    {
                        "from_cid": cid,
                        "single_flight_key": sf_key,
                        "repo_root": workspace_root,
                        "pid": os.getpid(),
                        "status": "failed",
                        "started_at": now,
                        "error": lane_state["last_auto_rotation_error"],
                    }
                )
                fail_event: dict[str, Any] = {
                    "action": "autonomic_red_shift_rotation_failed",
                    "cid": cid,
                    "level": lvl,
                    "role": role,
                    "reasons": list(reasons),
                    "launch_rc": 1,
                    "error": lane_state["last_auto_rotation_error"],
                    "handoff_md": str(handoff_md_path),
                    "handoff_json": str(handoff_json_path),
                    "dry_run": False,
                }
                self._emit(fail_event)
                return fail_event

        try:
            launch_proc = self.subprocess_runner(launch_cmd)
            launch_rc = int(getattr(launch_proc, "returncode", 1))
            launch_stdout = str(getattr(launch_proc, "stdout", "") or "")
            launch_stderr = str(getattr(launch_proc, "stderr", "") or "")
        except Exception as exc:
            launch_rc = 1
            launch_stdout = ""
            launch_stderr = f"{type(exc).__name__}: {exc}"

        new_cid = _extract_launched_cid(launch_stdout) if launch_rc == 0 else ""
        if launch_rc != 0 or not new_cid or new_cid == cid:
            lane_state["last_auto_rotation_error"] = (
                launch_stderr.strip()[:240] or f"launch_rc={launch_rc},new_cid={new_cid!r}"
            )
            write_atomic(self.state_path, state)
            _update_claim(
                {
                    "from_cid": cid,
                    "single_flight_key": sf_key,
                    "repo_root": workspace_root,
                    "pid": os.getpid(),
                    "status": "failed",
                    "started_at": now,
                    "error": lane_state["last_auto_rotation_error"],
                }
            )
            fail_event: dict[str, Any] = {
                "action": "autonomic_red_shift_rotation_failed",
                "cid": cid,
                "level": lvl,
                "role": role,
                "reasons": list(reasons),
                "launch_rc": launch_rc,
                "error": lane_state["last_auto_rotation_error"],
                "handoff_md": str(handoff_md_path),
                "handoff_json": str(handoff_json_path),
                "dry_run": False,
            }
            self._emit(fail_event)
            return fail_event

        # Commit idempotency marker immediately before rebind/retire.
        lane_state["auto_rotated_to_cid"] = new_cid
        lane_state["auto_rotated_at"] = now
        lane_state.pop("last_auto_rotation_error", None)
        write_atomic(self.state_path, state)
        _update_claim(
            {
                "from_cid": cid,
                "single_flight_key": sf_key,
                "repo_root": workspace_root,
                "pid": os.getpid(),
                "status": "completed",
                "started_at": now,
                "completed_at": now,
                "new_cid": new_cid,
                "level": lvl,
                "role": role,
                "next_slot": next_slot,
            }
        )
        self._patch_old_card_successor(card, new_cid, now)

        # Rebind active children for coordinator tiers (L0, L1, L2).
        rebind_rc: int | None = None
        if lvl in ("L0", "L1", "L2"):
            rebind_cmd = [
                "fractalpus",
                "bus",
                "rebind",
                "--all-active",
                "--from-parent",
                cid,
                "--to-parent",
                new_cid,
                "--repo-root",
                workspace_root,
            ]
            if self.shifts_dir is not None:
                rebind_cmd.extend(["--shifts-dir", str(self.shifts_dir)])
            try:
                rebind_proc = self.subprocess_runner(rebind_cmd)
                rebind_rc = int(getattr(rebind_proc, "returncode", 1))
            except Exception:
                rebind_rc = 1

        # Rebind logical handles in bus_directory.json (@l0, @cos*, etc.).
        rebound_keys = self._rebind_bus_directory_after_rotation(
            cid,
            new_cid,
            lvl=lvl,
            role=role,
            slot=next_slot,
            parent_cid=parent_cid,
            ops_dir=ops_dir,
        )

        # Non-recursively retire & archive the old shift (never kill live children or worktrees).
        retire_cmd = [
            "fractalpus",
            "bus",
            "retire",
            "--conversation-id",
            cid,
            "--archive",
            "--no-recursive",
            "--no-reap-orphans",
            "--no-worktree-cleanup",
            "--repo-root",
            workspace_root,
        ]
        if self.shifts_dir is not None:
            retire_cmd.extend(["--shifts-dir", str(self.shifts_dir)])
        try:
            retire_proc = self.subprocess_runner(retire_cmd)
            retire_rc = int(getattr(retire_proc, "returncode", 1))
        except Exception:
            retire_rc = 1

        event = {
            "action": "autonomic_red_shift_rotation",
            "cid": cid,
            "new_cid": new_cid,
            "level": lvl,
            "role": role,
            "next_slot": next_slot,
            "reasons": list(reasons),
            "compactions": compactions,
            "handoff_md": str(handoff_md_path),
            "handoff_json": str(handoff_json_path),
            "launch_rc": launch_rc,
            "rebind_rc": rebind_rc,
            "retire_rc": retire_rc,
            "rebound_directory_keys": rebound_keys,
            "dry_run": False,
        }
        record_merkle = getattr(self, "_record_merkle", None)
        if callable(record_merkle):
            try:
                record_merkle(event)
            except Exception:
                pass
        self._emit(event)
        return event

    def _check_red_zone_shift_rotations(
        self,
        all_cards_by_cid: dict[str, dict[str, Any]],
        state: dict[str, Any],
        now: float,
    ) -> list[dict[str, Any]]:
        """Monitor all 4 tiers (L0..L3): alert on YELLOW/RED and autonomically rotate stale RED shifts."""
        red_cooldown = _f("RED_ROTATION_ALERT_COOLDOWN_SEC", RED_ROTATION_ALERT_COOLDOWN_SEC)
        yellow_cooldown = _f("YELLOW_ROTATION_ALERT_COOLDOWN_SEC", YELLOW_ROTATION_ALERT_COOLDOWN_SEC)
        grace_sec = float(
            getattr(
                self,
                "red_auto_rotation_grace_sec",
                _f("RED_AUTO_ROTATION_GRACE_SEC", RED_AUTO_ROTATION_GRACE_SEC),
            )
        )
        write_atomic = _f("_write_json_atomic", _write_json_atomic)
        emitted: list[dict[str, Any]] = []
        assert self.state_path is not None
        lanes = state["lanes"]

        for cid, card in sorted(all_cards_by_cid.items()):
            lvl = str(card.get("level") or "").strip().upper()
            if lvl not in ALL_ROTATION_LEVELS:
                continue
            if self._is_entry_completed_or_inactive(card):
                continue
            existing_lane = lanes.get(cid)
            if (
                (isinstance(existing_lane, dict) and existing_lane.get("auto_rotated_to_cid"))
                or card.get("successor_cid")
                or card.get("auto_rotated_to_cid")
            ):
                continue

            zone, reasons, compactions = self._evaluate_card_zone(cid, card)
            if zone not in ("YELLOW", "RED"):
                continue

            lane_state = lanes.setdefault(cid, {})
            parent_cid = str(
                card.get("parent_cid") or card.get("parent_conversation_id") or ""
            ).strip()
            recipients: list[str] = [cid]
            if lvl in ("L1", "L2", "L3") and parent_cid and parent_cid != cid:
                recipients.append(parent_cid)

            if zone == "YELLOW":
                delivered_y = lane_state.setdefault("yellow_rotation_delivered_at", {})
                pending_y = lane_state.setdefault("yellow_rotation_pending_since", {})
                due_y = [
                    rec for rec in recipients
                    if rec not in delivered_y or now - delivered_y[rec] >= yellow_cooldown
                ]
                if not due_y:
                    continue
                alert_payload: dict[str, Any] = {
                    "event": "yellow_zone_rotation_alert",
                    "cid": cid,
                    "level": lvl,
                    "watchdog_zone": "YELLOW",
                    "reasons": reasons,
                    "recommended_action": "finish current atomic step and rotate cleanly via /shift-handoff before 400K tokens",
                }
                transports_y: dict[str, str] = {}
                errors_y: dict[str, str] = {}
                if not self.dry_run:
                    for rec_cid in due_y:
                        pending_y.setdefault(rec_cid, now)
                    write_atomic(self.state_path, state)
                    for rec_cid in due_y:
                        try:
                            transports_y[rec_cid] = self._deliver_urgent_handoff_alert(
                                rec_cid, alert_payload, sender_cid=cid, now=pending_y[rec_cid],
                            )
                        except Exception as exc:
                            errors_y[rec_cid] = type(exc).__name__
                            continue
                        delivered_y[rec_cid] = now
                        del pending_y[rec_cid]
                        write_atomic(self.state_path, state)
                else:
                    for rec_cid in due_y:
                        transports_y[rec_cid] = "dry_run"
                y_event: dict[str, Any] = {
                    "action": "yellow_zone_rotation_alert",
                    "cid": cid,
                    "level": lvl,
                    "watchdog_zone": "YELLOW",
                    "reasons": reasons,
                    "recipients": list(transports_y),
                    "errors": errors_y,
                    "transports": transports_y,
                    "dry_run": self.dry_run,
                }
                self._emit(y_event)
                emitted.append(y_event)
                continue

            # RED zone: 1) rate-limited urgent handoff alert
            if "red_rotation_delivered_at" not in lane_state:
                legacy = lane_state.pop("red_rotation_alert_at", None)
                lane_state["red_rotation_delivered_at"] = (
                    dict.fromkeys(recipients, legacy) if isinstance(legacy, (int, float)) else {}
                )
            delivered = lane_state["red_rotation_delivered_at"]
            pending = lane_state.setdefault("red_rotation_pending_since", {})
            due_red = [
                rec for rec in recipients
                if rec not in delivered or now - delivered[rec] >= red_cooldown
            ]
            if due_red:
                alert_payload = {
                    "event": "red_zone_rotation_alert",
                    "cid": cid,
                    "level": lvl,
                    "watchdog_zone": "RED",
                    "reasons": reasons,
                    "recommended_action": "invoke /shift-handoff and rotate to Shift N+1",
                }
                transports: dict[str, str] = {}
                errors: dict[str, str] = {}
                if not self.dry_run:
                    for rec_cid in due_red:
                        pending.setdefault(rec_cid, now)
                    write_atomic(self.state_path, state)
                    for rec_cid in due_red:
                        try:
                            transports[rec_cid] = self._deliver_urgent_handoff_alert(
                                rec_cid, alert_payload, sender_cid=cid, now=pending[rec_cid],
                            )
                        except Exception as exc:
                            errors[rec_cid] = type(exc).__name__
                            continue
                        delivered[rec_cid] = now
                        del pending[rec_cid]
                        write_atomic(self.state_path, state)
                    if transports:
                        lane_state["red_rotation_alert_count"] = int(lane_state.get("red_rotation_alert_count", 0)) + 1
                else:
                    for rec_cid in due_red:
                        transports[rec_cid] = "dry_run"

                event = {
                    "action": "red_zone_rotation_alert",
                    "cid": cid,
                    "level": lvl,
                    "watchdog_zone": "RED",
                    "reasons": reasons,
                    "recipients": list(transports),
                    "errors": errors,
                    "transports": transports,
                    "dry_run": self.dry_run,
                }
                self._emit(event)
                emitted.append(event)

            # RED zone: 2) autonomic lossless shift rotation after 60s grace (or immediately on compaction >= 1)
            red_first_seen = lane_state.get("red_first_seen_ts")
            if not isinstance(red_first_seen, (int, float)):
                red_first_seen = now
                if not self.dry_run:
                    lane_state["red_first_seen_ts"] = now
                    write_atomic(self.state_path, state)
            elapsed_red = max(0.0, now - float(red_first_seen))
            if compactions >= 1 or elapsed_red >= grace_sec:
                rot_event = self._auto_execute_red_shift_rotation(
                    cid,
                    card,
                    lvl=lvl,
                    reasons=reasons,
                    compactions=compactions,
                    lane_state=lane_state,
                    state=state,
                    now=now,
                    all_cards_by_cid=all_cards_by_cid,
                )
                if rot_event is not None:
                    emitted.append(rot_event)
        return emitted
