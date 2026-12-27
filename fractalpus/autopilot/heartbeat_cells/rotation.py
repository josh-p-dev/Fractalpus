"""Red-zone shift rotation evaluation and urgent handoff alert helpers."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from ._common import (
    RED_ROTATION_ALERT_COOLDOWN_SEC,
    _f,
    _read_json,
    _safe_inbox_cid,
    _write_json_atomic,
)


class _RotationMixin:
    """Shift budget evaluation and rate-limited RED rotation alerting."""

    def _resolve_shift_budgets_for_level(self, level: str) -> dict[str, float]:
        defaults: dict[str, float] = {
            "yellow_steps": 160.0,
            "red_steps": 280.0,
            "yellow_turns": 150.0,
            "red_turns": 240.0,
            "yellow_context_pct": 0.65,
            "red_context_pct": 0.85,
            "context_window_tokens": 1_000_000.0,
            "yellow_transcript_mb": 4.0,
            "red_transcript_mb": 10.0,
            "pcp_rotation_compactions": 2.0,
            "red_compactions": 4.0,
        }
        try:
            from fractalpus.config_loader import resolve_shift_budgets

            loaded = resolve_shift_budgets(self.repo_root, level=level)
            if isinstance(loaded, dict):
                defaults.update({k: float(v) for k, v in loaded.items() if isinstance(v, (int, float))})
                return defaults
        except Exception:
            pass
        try:
            from scripts.config_loader import resolve_shift_budgets

            loaded = resolve_shift_budgets(self.repo_root, level=level)
            if isinstance(loaded, dict):
                defaults.update({k: float(v) for k, v in loaded.items() if isinstance(v, (int, float))})
        except Exception:
            pass
        return defaults

    def _read_persisted_shift_state(self, cid: str, card: dict[str, Any]) -> dict[str, Any]:
        safe_cid_fn = _f("_safe_inbox_cid", _safe_inbox_cid)
        read_json = _f("_read_json", _read_json)
        candidates: list[Path] = []
        for key in ("artifact_dir", "artifactDirectoryPath"):
            raw = card.get(key)
            if isinstance(raw, str) and raw.strip():
                candidates.append(Path(raw.strip()) / "scratch" / ".fractalpus_shift_state.json")
        candidates.append(self.brain_dir / cid / "scratch" / ".fractalpus_shift_state.json")
        candidates.append(Path(tempfile.gettempdir()) / f"fractalpus_shift_state_{safe_cid_fn(cid)}.json")
        for cand in candidates:
            data = read_json(cand, None)
            if isinstance(data, dict):
                entry = data.get(cid)
                if isinstance(entry, dict):
                    return entry
        return {}

    def _evaluate_card_red_zone(
        self,
        cid: str,
        card: dict[str, Any],
    ) -> tuple[str, list[str]]:
        """Evaluate whether an active L0/L1 shift card is in RED staleness (pure stdlib)."""
        for zkey in ("watchdog_zone", "staleness_zone", "zone"):
            raw_z = str(card.get(zkey) or "").strip().upper()
            if raw_z == "RED":
                return "RED", [f"{zkey}=RED"]

        lvl = str(card.get("level") or "").strip().upper() or "L1"
        thresholds = self._resolve_shift_budgets_for_level(lvl)
        persisted = self._read_persisted_shift_state(cid, card)

        red_reasons: list[str] = []
        if str(persisted.get("level") or "").strip().lower() == "red" or str(
            persisted.get("last_zone") or ""
        ).strip().lower() == "red":
            prev_reasons = persisted.get("last_reasons")
            if isinstance(prev_reasons, list) and prev_reasons:
                red_reasons.extend(str(r) for r in prev_reasons if str(r).strip())
            else:
                red_reasons.append("persisted_state=red")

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
                red_tr_mb = float(thresholds.get("red_transcript_mb", 10.0))
                if size_mb >= red_tr_mb:
                    red_reasons.append(f"transcript={size_mb:.1f}MB >= {red_tr_mb:.1f}MB")
                else:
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

        red_turns = float(thresholds.get("red_turns", 240.0))
        if real_turns >= red_turns:
            red_reasons.append(f"turns={real_turns} >= {int(red_turns)}")

        if has_transcript:
            ctx_window = float(thresholds.get("context_window_tokens", 1_000_000.0))
            approx_tokens = latest_token_total if latest_token_total is not None else (total_text_bytes / 4.0)
            ctx_pct = (approx_tokens / ctx_window) if ctx_window > 0 else 0.0
            red_ctx = float(thresholds.get("red_context_pct", 0.85))
            if ctx_pct >= red_ctx:
                red_reasons.append(f"context={ctx_pct * 100:.0f}% >= {red_ctx * 100:.0f}%")

        eff_red_steps = max(float(thresholds.get("red_steps", 280.0)), 400.0) if has_transcript else float(thresholds.get("red_steps", 280.0))
        if eff_steps >= eff_red_steps:
            red_reasons.append(f"steps={eff_steps} >= {int(eff_red_steps)}")

        red_compactions = float(thresholds.get("red_compactions", 4.0))
        if compactions >= red_compactions:
            red_reasons.append(f"compactions={compactions} >= {int(red_compactions)}")

        if red_reasons:
            deduped = list(dict.fromkeys(red_reasons))
            return "RED", deduped
        return "GREEN", []

    def _deliver_urgent_handoff_alert(
        self,
        recipient_cid: str,
        alert_payload: dict[str, Any],
        *,
        sender_cid: str,
        now: float,
    ) -> str:
        """Deliver an URGENT HANDOFF envelope to ``recipient_cid``'s durable bus inbox."""
        safe_cid_fn = _f("_safe_inbox_cid", _safe_inbox_cid)
        msg_text = (
            f"[RED-ZONE ROTATION ALERT] Shift {alert_payload['cid']} ({alert_payload['level']}) "
            f"is in RED ({', '.join(alert_payload['reasons'])}). "
            "Invoke /shift-handoff and rotate cleanly to Shift N+1."
        )
        ops_dir = self.repo_root / ".ops"
        env_id = f"red-rot-{safe_cid_fn(sender_cid)}-{safe_cid_fn(recipient_cid)}-{now}"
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

    def _check_red_zone_shift_rotations(
        self,
        all_cards_by_cid: dict[str, dict[str, Any]],
        state: dict[str, Any],
        now: float,
    ) -> list[dict[str, Any]]:
        """Proactively alert active L0/L1 shifts in RED zone (rate-limited 1 per 15 min per CID)."""
        cooldown = _f("RED_ROTATION_ALERT_COOLDOWN_SEC", RED_ROTATION_ALERT_COOLDOWN_SEC)
        write_atomic = _f("_write_json_atomic", _write_json_atomic)
        emitted: list[dict[str, Any]] = []
        assert self.state_path is not None
        lanes = state["lanes"]
        for cid, card in sorted(all_cards_by_cid.items()):
            lvl = str(card.get("level") or "").strip().upper()
            if lvl not in ("L0", "L1"):
                continue
            if self._is_entry_completed_or_inactive(card):
                continue
            zone, reasons = self._evaluate_card_red_zone(cid, card)
            if zone != "RED":
                continue
            lane_state = lanes.setdefault(cid, {})
            parent_cid = str(
                card.get("parent_cid") or card.get("parent_conversation_id") or ""
            ).strip()
            recipients: list[str] = [cid]
            if lvl == "L1" and parent_cid and parent_cid != cid:
                recipients.append(parent_cid)

            if "red_rotation_delivered_at" not in lane_state:
                legacy = lane_state.pop("red_rotation_alert_at", None)
                lane_state["red_rotation_delivered_at"] = (
                    dict.fromkeys(recipients, legacy) if isinstance(legacy, (int, float)) else {}
                )
            delivered = lane_state["red_rotation_delivered_at"]
            pending = lane_state.setdefault("red_rotation_pending_since", {})
            recipients = [
                rec for rec in recipients
                if rec not in delivered or now - delivered[rec] >= cooldown
            ]
            if not recipients:
                continue

            alert_payload: dict[str, Any] = {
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
                for rec_cid in recipients:
                    pending.setdefault(rec_cid, now)
                write_atomic(self.state_path, state)
                for rec_cid in recipients:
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
                for rec_cid in recipients:
                    transports[rec_cid] = "dry_run"

            event: dict[str, Any] = {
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
        return emitted
