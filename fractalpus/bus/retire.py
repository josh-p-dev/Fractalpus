"""Cellular registration and implementations for retire, rotate, and wave-close commands."""
from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
import http.client
import json
import math
import os
import pathlib
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from fractalpus.bus import register_bus_command, resolve_org_bus

_SPECIATION_AMORTIZE_INTERVAL_S = 300.0
_SPECIATION_AMORTIZE_EVERY_N = 5
_RSI_AMORTIZE_INTERVAL_S = 300.0
_RSI_AMORTIZE_EVERY_N = 5


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_shift_card_active_or_legacy(
    shifts_dir: pathlib.Path | str | None,
    cid: str,
) -> dict[str, Any]:
    """Read a shift card from shifts/active/<cid>.json, falling back to legacy shifts/<cid>.json."""
    if not shifts_dir:
        return {}
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        return {}
    sdir = pathlib.Path(shifts_dir)
    if not sdir.is_dir():
        return {}
    from fractalpus.bus.self_cleaning_lease import active_shift_card_path

    try:
        active_path = active_shift_card_path(sdir, clean_cid)
    except ValueError:
        return {}
    if active_path.is_file():
        return _read_json_dict_safe(active_path)
    legacy_path = sdir / f"{clean_cid}.json"
    if legacy_path.is_file():
        return _read_json_dict_safe(legacy_path)
    return {}


def _merge_active_shift_cards_map(
    shifts_dir: pathlib.Path | str | None,
    base_cards_map: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Overlay valid shift cards from shifts/active/ on top of legacy base_cards_map."""
    merged: dict[str, dict[str, Any]] = {}
    if isinstance(base_cards_map, Mapping):
        for k, v in base_cards_map.items():
            if isinstance(v, dict):
                merged[str(k)] = v
    if not shifts_dir:
        return merged
    sdir = pathlib.Path(shifts_dir)
    if not sdir.is_dir():
        return merged
    from fractalpus.bus.self_cleaning_lease import list_active_shift_cards

    for card in list_active_shift_cards(sdir):
        card_cid = str(card.get("conversation_id") or card.get("cid") or "").strip()
        if card_cid:
            merged[card_cid] = card
    return merged


def _archive_retired_card_files(
    shifts_dir: pathlib.Path | str | None,
    cids: Sequence[str],
    *,
    ops_dir: pathlib.Path | str | None = None,
    cascade: bool = True,
    retired_fields: Mapping[str, Any] | None = None,
) -> list[str]:
    """Archive retired shift cards (active/ or legacy root -> archive/) and release active leases."""
    if not shifts_dir or not cids:
        return []
    sdir = pathlib.Path(shifts_dir)
    if not sdir.is_dir():
        return []
    from fractalpus.bus.self_cleaning_lease import LeaseManager, transition_shift_card_to_archive

    eff_ops_dir = pathlib.Path(ops_dir) if ops_dir is not None else (sdir.parent if sdir.name == "shifts" else sdir)
    eff_retired_fields: dict[str, Any] = {"retired": True, "active": False}
    if retired_fields:
        eff_retired_fields.update(retired_fields)
    lease_mgr = LeaseManager(eff_ops_dir, shifts_dir=sdir)
    moved: list[str] = []
    for raw_cid in cids:
        cid = str(raw_cid or "").strip()
        if not cid:
            continue
        try:
            if lease_mgr.has_active_lease(cid) and lease_mgr.get_lease(cid) is not None:
                receipt = lease_mgr.release_lease(
                    cid,
                    cascade=cascade,
                    retired_fields=eff_retired_fields,
                )
                for archived in receipt.get("archived_cards", []):
                    if archived not in moved:
                        moved.append(archived)
                for err in receipt.get("errors") or ():
                    if isinstance(err, Mapping):
                        detail = f"{err.get('stage')}:{err.get('cid')}: {err.get('error')}"
                    else:
                        detail = str(err)
                    _log_degraded_hook(
                        "self_cleaning_lease_release",
                        RuntimeError(detail),
                        ops_dir=eff_ops_dir,
                    )
                continue
            dst = transition_shift_card_to_archive(
                sdir,
                cid,
                retired_fields=eff_retired_fields,
            )
            if dst is not None and str(dst) not in moved:
                moved.append(str(dst))
        except (OSError, ValueError) as exc:
            _log_degraded_hook("self_cleaning_lease_archive", exc, ops_dir=eff_ops_dir)
            continue
    return moved


def normalize_loopback_address(address: str) -> str:
    """Rewrite a ``localhost`` host to ``127.0.0.1`` while preserving non-localhost hosts and IPv6 literals."""
    raw = str(address or "").strip()
    if not raw:
        return ""
    if "://" in raw:
        parts = urlsplit(raw)
        host = parts.hostname or ""
        if host.lower() != "localhost":
            return raw
        auth = ""
        if parts.username is not None:
            auth = parts.username
            if parts.password is not None:
                auth = f"{auth}:{parts.password}"
            auth = f"{auth}@"
        port_suffix = f":{parts.port}" if parts.port is not None else ""
        netloc = f"{auth}127.0.0.1{port_suffix}"
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    if raw.startswith("["):
        return raw
    if ":" in raw:
        host_part, port_part = raw.rsplit(":", 1)
        if port_part.isdigit() and host_part.lower() == "localhost":
            return f"127.0.0.1:{port_part}"
        return raw
    if raw.lower() == "localhost":
        return "127.0.0.1"
    return raw


def _parse_cs_endpoint(address: str) -> tuple[str, str, int]:
    normalized = normalize_loopback_address(address)
    if not normalized:
        raise ValueError("ConversationService address is empty.")
    target = normalized if "://" in normalized else f"http://{normalized}"
    parts = urlsplit(target)
    scheme = (parts.scheme or "http").lower()
    host = parts.hostname or ""
    if not host:
        raise ValueError(f"Invalid ConversationService address: {address!r}")
    port = parts.port if parts.port is not None else (443 if scheme == "https" else 80)
    return scheme, host, port


_KEEPALIVE_RECONNECT_ERRORS = (
    http.client.BadStatusLine,
    http.client.RemoteDisconnected,
    ConnectionResetError,
    BrokenPipeError,
    http.client.HTTPException,
)


class _KeepAliveCSClient:
    """Thread-local HTTP keep-alive client for Antigravity ConversationService RPCs."""

    def __init__(self, addr: str, csrf: str, timeout: float = 30.0) -> None:
        self.raw_address = str(addr or "").strip()
        self.address = normalize_loopback_address(self.raw_address)
        self.csrf = str(csrf or "").strip()
        self.timeout = max(0.1, float(timeout))
        self._scheme, self._host, self._port = _parse_cs_endpoint(self.address)
        self._conn: http.client.HTTPConnection | None = None

    def _ensure_conn(self) -> http.client.HTTPConnection:
        if self._conn is None:
            if self._scheme == "https":
                self._conn = http.client.HTTPSConnection(
                    self._host, self._port, timeout=self.timeout
                )
            else:
                self._conn = http.client.HTTPConnection(
                    self._host, self._port, timeout=self.timeout
                )
        return self._conn

    def close(self) -> None:
        conn = self._conn
        self._conn = None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    def call(
        self,
        method: str,
        payload: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        eff_timeout = max(0.1, float(timeout)) if timeout is not None else self.timeout
        body_bytes = json.dumps(payload).encode("utf-8")
        path = f"/product.v1.ConversationService/{method}"
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": self.csrf,
            "Connection": "keep-alive",
        }
        last_exc: BaseException | None = None
        for attempt in range(2):
            conn = self._ensure_conn()
            conn.timeout = eff_timeout
            try:
                conn.request("POST", path, body=body_bytes, headers=headers)
                resp = conn.getresponse()
                raw_body = resp.read()
                if resp.status >= 400:
                    text = raw_body.decode("utf-8", errors="replace")
                    raise RuntimeError(
                        f"ConversationService/{method} HTTP {resp.status}: {text}"
                    )
                if not raw_body:
                    return {}
                parsed = json.loads(raw_body.decode("utf-8"))
                return parsed if isinstance(parsed, dict) else {"result": parsed}
            except _KEEPALIVE_RECONNECT_ERRORS as exc:
                last_exc = exc
                self.close()
                if attempt == 0:
                    continue
                raise
            except OSError:
                self.close()
                raise
        if last_exc is not None:
            raise last_exc
        return {}


_KEEPALIVE_TLS = threading.local()


def get_keepalive_cs_client(
    addr: str,
    csrf: str,
    timeout: float = 30.0,
) -> _KeepAliveCSClient:
    """Return a thread-local keep-alive ConversationService client for ``(addr, csrf)``."""
    norm_addr = normalize_loopback_address(addr)
    clean_csrf = str(csrf or "").strip()
    key = (norm_addr, clean_csrf)
    clients: dict[tuple[str, str], _KeepAliveCSClient] | None = getattr(
        _KEEPALIVE_TLS, "clients", None
    )
    if clients is None:
        clients = {}
        _KEEPALIVE_TLS.clients = clients
    client = clients.get(key)
    if client is None:
        client = _KeepAliveCSClient(norm_addr, clean_csrf, timeout=timeout)
        clients[key] = client
    else:
        client.timeout = max(0.1, float(timeout))
    return client


def fast_retire_conversation(
    cid: str,
    *,
    archive: bool = True,
    prefix: str = "[SHIFT-ENDED]",
    title: str | None = None,
    tags: Sequence[str] | None = None,
    shifts_dir: pathlib.Path | str | None = None,
    ops_dir: pathlib.Path | str | None = None,
    repo_root: pathlib.Path | str | None = None,
    budget_reservation_id: str = "",
    actual_usd: float | None = None,
    rollback_budget: bool = False,
    call_cs_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Retire a single conversation via keep-alive loopback RPC and O(1) shift-card archive."""
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        raise ValueError("conversation id must be non-empty")

    eff_ops_dir: pathlib.Path | None = (
        pathlib.Path(ops_dir)
        if ops_dir is not None
        else (pathlib.Path(repo_root) / ".ops" if repo_root is not None else None)
    )
    eff_shifts_dir: pathlib.Path | None = (
        pathlib.Path(shifts_dir)
        if shifts_dir is not None
        else (
            eff_ops_dir / "shifts"
            if (eff_ops_dir is not None and (eff_ops_dir / "shifts").is_dir())
            else None
        )
    )

    if call_cs_fn is not None:
        rpc = call_cs_fn
    else:
        from fractalpus.bus_cells._cs_endpoint_store import resolve_cs_credentials

        addr, csrf = resolve_cs_credentials(ops_dir=eff_ops_dir)
        if not addr or not csrf:
            raise RuntimeError(
                "ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN missing in environment."
            )
        rpc = get_keepalive_cs_client(addr, csrf, timeout=30.0).call

    if title is not None and tags is not None:
        existing_title = str(title)
        existing_tags = [str(t) for t in tags if str(t or "").strip()]
    else:
        get_resp = rpc("GetConversation", {"conversationId": clean_cid})
        conv = (
            get_resp.get("conversation")
            if isinstance(get_resp, dict) and isinstance(get_resp.get("conversation"), dict)
            else (get_resp if isinstance(get_resp, dict) else {})
        )
        annotations = (
            conv.get("annotations") if isinstance(conv.get("annotations"), dict) else {}
        )
        existing_title = (
            str(title)
            if title is not None
            else str(annotations.get("title") or conv.get("title") or "")
        )
        raw_tags = (
            tags
            if tags is not None
            else (annotations.get("tags") or conv.get("tags") or [])
        )
        if isinstance(raw_tags, Sequence) and not isinstance(raw_tags, (str, bytes)):
            existing_tags = [str(t) for t in raw_tags if str(t or "").strip()]
        else:
            existing_tags = []

    eff_prefix = str(prefix or "[SHIFT-ENDED]").strip()
    if eff_prefix and not existing_title.startswith(eff_prefix):
        new_title = f"{eff_prefix} {existing_title}".strip()
    else:
        new_title = existing_title
    new_tags = list(dict.fromkeys([*existing_tags, "shift-ended"]))
    effective_archived = bool(archive)

    rpc(
        "UpdateConversation",
        {
            "conversationId": clean_cid,
            "annotations": {
                "title": new_title,
                "pinned": False,
                "archived": effective_archived,
                "tags": new_tags,
            },
        },
    )

    res_id = str(budget_reservation_id or "").strip()
    archived_cards: list[str] = []
    if eff_shifts_dir is not None and eff_shifts_dir.is_dir():
        archived_cards = _archive_retired_card_files(
            eff_shifts_dir,
            [clean_cid],
            ops_dir=eff_ops_dir,
            cascade=False,
            retired_fields={"title": new_title, "archived": effective_archived},
        )
        if not res_id:
            card_data: dict[str, Any] = {}
            if archived_cards:
                card_data = _read_json_dict_safe(pathlib.Path(archived_cards[0]))
            if not card_data:
                card_data = _read_shift_card_active_or_legacy(eff_shifts_dir, clean_cid)
            res_id = str(card_data.get("budget_reservation_id") or "").strip()

    if res_id and eff_ops_dir is not None and eff_ops_dir.exists():
        try:
            ob = resolve_org_bus()
            budget_ledger = (
                ob.get_budget_ledger(ops_dir=eff_ops_dir)
                if hasattr(ob, "get_budget_ledger")
                else None
            )
            if budget_ledger is None:
                from fractalpus.budget.ledger import BudgetLedger

                budget_ledger = BudgetLedger(eff_ops_dir / "budget.sqlite")
            _finalize_budget_reservation_on_retire(
                ob,
                budget_ledger,
                res_id,
                passed_flag=not rollback_budget,
                actual_usd=actual_usd,
                rollback_flag=rollback_budget,
                target_ops=eff_ops_dir,
            )
        except Exception as exc:
            _log_degraded_hook("budget_finalize_launch", exc, ops_dir=eff_ops_dir)

    return {
        "conversation_id": clean_cid,
        "retired": clean_cid,
        "new_title": new_title,
        "archived": effective_archived,
        "cards_archived": archived_cards,
        "retired_utc": _utc_now_iso(),
        "fast_retire": True,
    }


def _slim_retire_output(payload: Any) -> Any:
    """Return compact single-line summary dict for default bus retire stdout."""
    if not isinstance(payload, dict):
        return payload
    out: dict[str, Any] = {}
    for k in (
        "conversation_id",
        "retired",
        "archived",
        "new_title",
        "retired_utc",
        "descendant_errors",
        "errors",
        "all_completed",
        "selected_count",
        "retired_count",
        "dry_run",
        "manifest",
    ):
        if k in payload:
            out[k] = payload[k]
    pr = payload.get("post_retire")
    if isinstance(pr, dict):
        out["post_retire_ok"] = bool(pr.get("ok", True))
        out["post_retire"] = {
            "ok": bool(pr.get("ok", True)),
            "retired_count": int(pr.get("retired_count", 0) or 0),
            "budget_settled": list(pr.get("budget_settled") or []),
        }
    return out


def _log_degraded_hook(
    organ: str,
    exc: BaseException,
    *,
    ops_dir: pathlib.Path | None = None,
) -> None:
    """Record degraded optional hook via record_degraded_organ (lazy) or stderr fallback."""
    detail = f"{type(exc).__name__}: {exc}"
    try:
        from fractalpus.bus_cells import _deps as _bus_deps

        recorder = getattr(_bus_deps, "record_degraded_organ", None)
        if callable(recorder):
            try:
                recorder(organ, exc, ops_dir=ops_dir)
                return
            except TypeError:
                try:
                    recorder(organ, detail)
                    return
                except Exception:
                    pass
    except Exception:
        pass
    print(f"[retire-hook] degraded organ={organ}: {detail}", file=sys.stderr, flush=True)


def _emit_bus_decision_effect(
    *,
    organ_id: str,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"bus:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _atomic_write_json_local(path: pathlib.Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_json_dict_safe(path: pathlib.Path) -> dict[str, Any]:
    try:
        if not path.is_file():
            return {}
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _extract_latency_s(card: dict[str, Any], ctx: dict[str, Any]) -> float | None:
    for src in (card, ctx):
        for key in ("wall_seconds", "latency_s", "duration_s"):
            raw = src.get(key)
            if raw is None or isinstance(raw, bool):
                continue
            try:
                val = float(raw)
                if math.isfinite(val) and val >= 0.0:
                    return val
            except (TypeError, ValueError):
                continue
    end_dt: datetime | None = None
    for src in (card, ctx):
        for end_key in ("retired_utc", "completed_utc", "ended_utc"):
            end_dt = _parse_iso_utc(src.get(end_key))
            if end_dt is not None:
                break
        if end_dt is not None:
            break
    if end_dt is None:
        end_dt = datetime.now(timezone.utc)
    for src in (card, ctx):
        for key in ("launch_utc", "created_utc"):
            start_dt = _parse_iso_utc(src.get(key))
            if start_dt is None:
                continue
            elapsed = (end_dt - start_dt).total_seconds()
            if math.isfinite(elapsed) and elapsed >= 0.0:
                return round(elapsed, 3)
    return None


def _resolve_retire_wave_id(
    wave_id: str | None,
    ctx: dict[str, Any],
    card: dict[str, Any],
    repo_root: pathlib.Path,
) -> str:
    """Resolve wave_id from explicit arg, ctx, card, env, active MISSION.json, or release fallback."""
    for candidate in (
        wave_id,
        ctx.get("wave_id"),
        card.get("wave_id"),
        os.environ.get("FRACTALPUS_WAVE_ID"),
    ):
        text = str(candidate or "").strip()
        if text:
            return text
    mission = _read_json_dict_safe(repo_root / ".ops" / "MISSION.json")
    if (
        str(mission.get("status") or "").strip().lower() == "active"
        and mission.get("superseded_by") is None
    ):
        active_wave = mission.get("active_wave")
        if isinstance(active_wave, dict):
            for key in ("wave", "wave_id", "id"):
                val = str(active_wave.get(key) or "").strip()
                if val:
                    return val
        for key in ("wave_id", "active_wave_id"):
            val = str(mission.get(key) or "").strip()
            if val:
                return val
        rev = mission.get("revision")
        if isinstance(rev, int) and not isinstance(rev, bool) and rev > 0:
            return f"rev{rev}"
    try:
        import fractalpus

        ver = str(getattr(fractalpus, "__version__", "") or "").strip()
        if ver:
            return f"release-v{ver.lstrip('v')}"
    except Exception:
        pass
    return "release-untagged"


def _resolve_active_gear(
    cid: str,
    card: dict[str, Any],
    ctx: dict[str, Any],
    target_ops: pathlib.Path,
) -> str:
    """Resolve actual launched gear from card, routing_ledger.jsonl, or ctx (never default to 'cruise')."""
    for key in ("active_gear", "gear"):
        val = str(card.get(key) or "").strip().lower()
        if val and val != "unknown":
            return val

    receipt_id = str(card.get("routing_receipt_id") or ctx.get("routing_receipt_id") or "").strip()
    ledger_path = target_ops / "routing_ledger.jsonl"
    if ledger_path.is_file() and (receipt_id or cid):
        try:
            _tail_bytes = 262144
            with ledger_path.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                if size > _tail_bytes:
                    fh.seek(size - _tail_bytes)
                    fh.readline()  # discard partial leading line
                else:
                    fh.seek(0)
                lines = fh.read().decode("utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        for raw_line in reversed(lines):
            line = raw_line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            row_rid = str(row.get("receipt_id") or "").strip()
            row_cid = str(row.get("conversation_id") or "").strip()
            if receipt_id:
                matched = row_rid == receipt_id
            else:
                matched = bool(cid and row_cid == cid)
            if not matched:
                continue
            row_gear = str(row.get("active_gear") or row.get("selected_gear") or row.get("gear") or "").strip().lower()
            if not row_gear or row_gear == "unknown":
                jev = row.get("jev_signals")
                if isinstance(jev, dict):
                    tb = jev.get("thompson_bandit")
                    if isinstance(tb, dict):
                        row_gear = str(tb.get("selected_gear") or "").strip().lower()
            if row_gear and row_gear != "unknown":
                return row_gear
            if receipt_id:
                # Exact receipt matched with missing/unknown gear: do not fall back to an earlier dispatch.
                break

    for key in ("active_gear", "gear"):
        val = str(ctx.get(key) or "").strip().lower()
        if val and val != "unknown":
            return val

    return "unknown"


_DECISION_EFFECT_KEYS: tuple[str, ...] = (
    "decision_contract",
    "decision_effect",
    "decision_contracts",
    "decision_effects",
    "operational_credit",
    "downstream_consumed",
    "claimed_state",
    "decision_state",
    "operational_state",
    "decision_effect_state",
)


def _has_nested_unconsumed_veto(src: Mapping[str, Any]) -> bool:
    if src.get("downstream_consumed") is False:
        return True
    for nested_key in ("decision_contract", "decision_effect", "detail"):
        nested = src.get(nested_key)
        if isinstance(nested, Mapping) and nested.get("downstream_consumed") is False:
            return True
    for list_key in ("decision_contracts", "decision_effects"):
        items = src.get(list_key)
        if isinstance(items, list):
            for entry in items:
                if isinstance(entry, Mapping) and entry.get("downstream_consumed") is False:
                    return True
    return False


def _evaluate_retire_decision_effect(
    compatible_sources: Sequence[dict[str, Any]],
    *,
    merged_out: bool,
    rolled_back: bool,
) -> dict[str, Any]:
    """Enforce DecisionEffectV1 operational_credit discipline without overwriting vetoes."""
    has_fields = any(
        k in src and src[k] is not None
        for src in compatible_sources
        for k in _DECISION_EFFECT_KEYS
    )
    if not has_fields:
        return {
            "decision_effect_enforced": False,
            "operational_credit": 0.0,
            "decision_effect_state": "UNVERIFIED_MERGE_ONLY" if merged_out else "UNVERIFIED",
            "decision_effect_gate_failures": [],
        }
    if rolled_back:
        return {
            "decision_effect_enforced": True,
            "operational_credit": 0.0,
            "decision_effect_state": "ROLLED_BACK",
            "decision_effect_gate_failures": ["rolled_back"],
        }

    try:
        from fractalpus.effective_work import evaluate_decision_effect_gates
    except Exception:
        return {
            "decision_effect_enforced": True,
            "operational_credit": 0.0,
            "decision_effect_state": "INVOKED" if merged_out else "AVAILABLE",
            "decision_effect_gate_failures": ["decision_effect_evaluator_unavailable"],
        }

    explicit_unconsumed = any(_has_nested_unconsumed_veto(src) for src in compatible_sources)
    failures: list[str] = []
    pairs: list[tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]] = []

    # Collect producer / default_on vetoes across ALL compatible sources so no overwrite can hide them.
    all_producers: set[str] = set()
    has_default_on_false = False
    for src in compatible_sources:
        containers: list[Mapping[str, Any]] = [src]
        for nk in ("decision_contract", "decision_effect", "detail"):
            if isinstance(src.get(nk), Mapping):
                containers.append(src[nk])
        for lk in ("decision_contracts", "decision_effects"):
            if src.get(lk) is not None and not isinstance(src.get(lk), list):
                failures.append(f"invalid_{lk}:must_be_list")
            elif isinstance(src.get(lk), list):
                for entry in src[lk]:
                    if not isinstance(entry, Mapping):
                        failures.append(f"invalid_{lk}:entry_must_be_object")
                    else:
                        containers.append(entry)
        for m in containers:
            if m.get("default_on") is False:
                has_default_on_false = True
            for pk in ("producer_id", "producer", "organ_id", "capability_id"):
                pv = m.get(pk)
                if isinstance(pv, str) and pv.strip():
                    all_producers.add(pv.strip())

        c_raw = src.get("decision_contract")
        e_raw = src.get("decision_effect")
        if c_raw is not None and not isinstance(c_raw, dict):
            failures.append("invalid_decision_contract:must_be_object")
            c_raw = None
        if e_raw is not None and not isinstance(e_raw, dict):
            failures.append("invalid_decision_effect:must_be_object")
            e_raw = None
        if c_raw is not None or e_raw is not None:
            pairs.append((src, c_raw, e_raw))

        c_list = [x for x in (src.get("decision_contracts") or []) if isinstance(x, dict)]
        e_list = [x for x in (src.get("decision_effects") or []) if isinstance(x, dict)]
        if c_list or e_list:
            matched_c: set[int] = set()
            for e_entry in e_list:
                e_prod = str(e_entry.get("producer_id") or e_entry.get("organ_id") or "").strip()
                pair_c: dict[str, Any] | None = None
                for ci, c_entry in enumerate(c_list):
                    if ci in matched_c:
                        continue
                    c_prod = str(c_entry.get("producer_id") or c_entry.get("organ_id") or "").strip()
                    if (e_prod and e_prod == c_prod) or (len(c_list) == 1 and len(e_list) == 1):
                        pair_c = c_entry
                        matched_c.add(ci)
                        break
                pairs.append((src, pair_c, e_entry))
            for ci, c_entry in enumerate(c_list):
                if ci not in matched_c:
                    pairs.append((src, c_entry, None))

        if not (c_raw is not None or e_raw is not None or c_list or e_list) and any(
            k in src and src[k] is not None for k in _DECISION_EFFECT_KEYS
        ):
            pairs.append((src, None, None))

    if has_default_on_false:
        failures.append("missing_default_on_activation")
    if len(all_producers) > 1:
        failures.append("conflicting_producer_id")
    if explicit_unconsumed:
        failures.append("downstream_not_consumed")

    eval_states: list[str] = []
    all_credited = bool(pairs) and not failures
    for src, c_item, e_item in pairs:
        gate_res = evaluate_decision_effect_gates(src, contract=c_item, effect=e_item)
        failures.extend(str(f) for f in (gate_res.get("gate_failures") or []))
        eff_state = str(gate_res.get("effective_state") or "AVAILABLE")
        eval_states.append(eff_state)
        if float(gate_res.get("operational_credit") or 0.0) <= 0.0:
            all_credited = False

    dedup_failures = list(dict.fromkeys(failures))
    if explicit_unconsumed or not all_credited or dedup_failures:
        fallback_state = next(
            (s for s in eval_states if s not in {"CONSUMED", "EFFECTIVE"}),
            "INVOKED" if merged_out else "AVAILABLE",
        )
        return {
            "decision_effect_enforced": True,
            "operational_credit": 0.0,
            "decision_effect_state": fallback_state,
            "decision_effect_gate_failures": dedup_failures,
        }

    return {
        "decision_effect_enforced": True,
        "operational_credit": 1.0,
        "decision_effect_state": "EFFECTIVE",
        "decision_effect_gate_failures": [],
    }


def _extract_predicted_defect_prob(sources: Sequence[dict[str, Any]]) -> float | None:
    for src in sources:
        for key in ("predicted_defect_prob", "failure_probability", "predicted_prob"):
            raw = src.get(key)
            if raw is None or isinstance(raw, bool):
                continue
            try:
                val = float(raw)
                if math.isfinite(val) and 0.0 <= val <= 1.0:
                    return val
            except (TypeError, ValueError):
                continue
    return None


def _attribute_and_record_causal_blame_on_retire(
    *,
    target_ops: pathlib.Path,
    shift_records: list[dict[str, Any]],
) -> dict[str, Any]:
    """Run CausalSCM blame attribution on retired outcomes and feed Brier calibration."""
    if not target_ops.exists() or not shift_records:
        return {"blame_records_emitted": 0, "brier_outcomes_emitted": 0, "blame_ids": []}

    from fractalpus.calibration.brier_tracker import record_causal_blame_outcome
    from fractalpus.causal_replay import (
        append_causal_blame_record,
        build_retire_causal_blame_record,
    )

    blame_emitted = 0
    brier_emitted = 0
    blame_ids: list[str] = []
    outcomes_path = target_ops / "calibration_outcomes.jsonl"

    for rec in shift_records:
        is_verified = rec.get("outcome_verified") is True
        is_rolled_back = rec.get("rolled_back") is True
        if not is_verified and not is_rolled_back:
            continue
        blame_rec = build_retire_causal_blame_record(
            conversation_id=str(rec.get("conversation_id") or ""),
            wave_id=str(rec.get("wave_id") or ""),
            role=str(rec.get("role") or "coordinator"),
            level=str(rec.get("level") or "L2"),
            model=str(rec.get("model") or ""),
            active_gear=str(rec.get("active_gear") or "unknown"),
            pr_number=rec.get("pr_number"),
            candidate_sha=str(rec.get("candidate_sha") or ""),
            outcome_verified=is_verified,
            retirement_only=not is_verified,
            verified_pass=bool(rec.get("passed", False)),
            rolled_back=is_rolled_back,
            merged=bool(rec.get("merged", False)),
            ci_passed=rec.get("ci_passed") if rec.get("ci_evaluated") else None,
            first_pass_ci=rec.get("first_pass_ci") if rec.get("ci_evaluated") else None,
            independent_verifier_passed=(
                rec.get("independent_verifier_passed") if rec.get("verifier_evaluated") else None
            ),
            verifier_verdict=str(rec.get("verifier_verdict") or ""),
            operational_credit=float(rec.get("operational_credit") or 0.0),
            decision_effect_state=str(rec.get("decision_effect_state") or ""),
            decision_effect_enforced=bool(rec.get("decision_effect_enforced", False)),
            predicted_prob=rec.get("predicted_prob"),
            failure_source="retire",
        )
        append_causal_blame_record(target_ops, blame_rec)
        blame_emitted += 1
        blame_ids.append(blame_rec["blame_id"])
        rec["blame_id"] = blame_rec["blame_id"]
        rec["primary_blame_node"] = blame_rec["primary_blame_node"]
        rec["primary_blame_responsibility"] = blame_rec["primary_blame_responsibility"]
        rec["failure_signature"] = blame_rec["failure_signature"]
        try:
            if record_causal_blame_outcome(blame_rec, outcomes_path=outcomes_path) is not None:
                brier_emitted += 1
        except Exception as exc:
            _log_degraded_hook("brier_tracker", exc, ops_dir=target_ops)

    return {
        "blame_records_emitted": blame_emitted,
        "brier_outcomes_emitted": brier_emitted,
        "blame_ids": blame_ids,
    }


def _transfer_integration_backlog_custody_on_retire(
    *,
    target_ops: pathlib.Path,
    retired_cids: list[str],
    cards_by_cid: dict[str, dict[str, Any]],
    ctx: dict[str, Any],
    successor_owner: str = "org",
) -> dict[str, Any]:
    """Transactionally transfer open backlog items from retiring workers without drops."""
    from fractalpus.effective_work import (
        INTEGRATION_BACKLOG_FILENAME,
        INTEGRATION_BACKLOG_SCHEMA_VERSION,
        STATUS_INTEGRATION_GAP,
        STATUS_UNREALIZED_POTENTIAL,
        _atomic_write_json,
        _backlog_lock,
        _read_backlog_strict,
    )

    backlog_path = target_ops / INTEGRATION_BACKLOG_FILENAME
    staged_items: list[tuple[str, dict[str, Any]]] = []
    for cid in retired_cids:
        card = cards_by_cid.get(cid, {})
        for key in ("staged_backlog_items", "integration_backlog_items", "unrealized_potential_items"):
            raw_list = card.get(key)
            if isinstance(raw_list, list):
                for item in raw_list:
                    if isinstance(item, dict):
                        staged_items.append((cid, item))
    for key in ("staged_backlog_items", "integration_backlog_items", "unrealized_potential_items"):
        raw_list = ctx.get(key)
        if isinstance(raw_list, list):
            fallback_cid = retired_cids[0] if retired_cids else "unknown"
            for item in raw_list:
                if isinstance(item, dict):
                    staged_items.append((fallback_cid, item))

    if not backlog_path.is_file() and not staged_items:
        return {
            "ok": True,
            "transferred_count": 0,
            "transferred_item_ids": [],
            "preserved_open_count": 0,
            "skipped": "no_backlog",
        }

    departing_tokens: set[str] = set()
    for cid in retired_cids:
        c = cid.strip()
        if not c:
            continue
        departing_tokens.update({c.lower(), f"worker:{c}".lower()})
        card = cards_by_cid.get(cid, {})
        slot_val = str(card.get("slot") or ctx.get("slot") or "").strip()
        if slot_val:
            departing_tokens.update(
                {slot_val.lower(), f"worker:{slot_val}".lower(), f"slot:{slot_val}".lower()}
            )
        for owner_key in ("owner", "worker_id"):
            ov = str(card.get(owner_key) or "").strip()
            if ov and ov.lower() != "org":
                departing_tokens.add(ov.lower())
    for owner_key in ("owner", "worker_id"):
        ov = str(ctx.get(owner_key) or "").strip()
        if ov and ov.lower() != "org":
            departing_tokens.add(ov.lower())

    requested_successor = str(
        ctx.get("successor_owner") or ctx.get("transfer_owner_to") or successor_owner or "org"
    ).strip() or "org"
    new_owner = "org" if requested_successor.lower() in departing_tokens else requested_successor
    now = _utc_now_iso()
    target_ops.mkdir(parents=True, exist_ok=True)
    transferred_ids: list[str] = []

    with _backlog_lock(backlog_path):
        data = _read_backlog_strict(backlog_path)
        raw_entries = data.get("entries") or {}
        if not isinstance(raw_entries, dict):
            raise ValueError(f"Invalid backlog entries container at {backlog_path}")
        store: dict[str, dict[str, Any]] = {}
        for k, v in raw_entries.items():
            if not isinstance(k, str) or not isinstance(v, dict):
                raise ValueError(f"Malformed integration backlog entry {k!r} at {backlog_path}")
            store[k] = dict(v)
        before_open_ids = {
            k for k, v in store.items() if str(v.get("status") or "open").strip().lower() not in {"resolved", "closed", "done"}
        }
        changed = False

        for item_id, entry in store.items():
            status_norm = str(entry.get("status") or "open").strip().lower()
            if status_norm in {"resolved", "closed", "done"}:
                continue
            cur_owner = str(entry.get("owner") or "").strip()
            if cur_owner.lower() in departing_tokens:
                prev_owners = [
                    str(x) for x in (entry.get("previous_owners") or []) if isinstance(x, str) and x.strip()
                ]
                if cur_owner and cur_owner != new_owner and cur_owner not in prev_owners:
                    prev_owners.append(cur_owner)
                sources = [
                    str(x) for x in (entry.get("sources") or []) if isinstance(x, str) and x.strip()
                ]
                if "worker_retire_custody_transfer" not in sources:
                    sources.append("worker_retire_custody_transfer")
                entry["owner"] = new_owner
                entry["owner_scope"] = "org"
                entry["previous_owners"] = prev_owners
                entry["operational_credit"] = 0.0
                entry["compost_eligible"] = False
                entry["sources"] = sources
                entry["last_seen_utc"] = now
                entry["transferred_at_utc"] = now
                entry["custody_transfer_count"] = int(entry.get("custody_transfer_count") or 0) + 1
                transferred_ids.append(item_id)
                changed = True

        for src_cid, raw in staged_items:
            item_id = str(raw.get("item_id") or raw.get("organ_id") or raw.get("id") or "").strip()
            if not item_id:
                continue
            prev = store.get(item_id)
            if prev is not None:
                prev_status = str(prev.get("status") or "open").strip().lower()
                if prev_status in {"resolved", "closed", "done"}:
                    continue
                prev_owner = str(prev.get("owner") or "").strip()
                if prev_owner and prev_owner.lower() != "org" and prev_owner.lower() not in departing_tokens:
                    # Do not steal custody from another active worker.
                    continue
                prev_base = dict(prev)
            else:
                prev_base = {}
            prev_owners = [
                str(x) for x in (prev_base.get("previous_owners") or []) if isinstance(x, str) and x.strip()
            ]
            departing_label = f"worker:{src_cid}"
            if departing_label != new_owner and departing_label not in prev_owners:
                prev_owners.append(departing_label)
            sources = [str(x) for x in (prev_base.get("sources") or []) if isinstance(x, str) and x.strip()]
            if "worker_retire_custody_transfer" not in sources:
                sources.append("worker_retire_custody_transfer")
            store[item_id] = {
                **prev_base,
                "item_id": item_id,
                "organ_id": str(raw.get("organ_id") or prev_base.get("organ_id") or item_id),
                "kind": str(raw.get("kind") or prev_base.get("kind") or "organ"),
                "rel_path": str(raw.get("rel_path") or prev_base.get("rel_path") or ""),
                "classification": str(raw.get("classification") or prev_base.get("classification") or STATUS_UNREALIZED_POTENTIAL),
                "gap_type": str(raw.get("gap_type") or prev_base.get("gap_type") or STATUS_INTEGRATION_GAP),
                "status": "open",
                "owner": new_owner,
                "owner_scope": "org",
                "previous_owners": prev_owners,
                "operational_credit": 0.0,
                "compost_eligible": False,
                "recommended_action": str(raw.get("recommended_action") or prev_base.get("recommended_action") or "diagnose_and_integrate"),
                "diagnostic_checks": [
                    str(c) for c in (raw.get("diagnostic_checks") or prev_base.get("diagnostic_checks") or ["check_trigger", "check_discovery", "check_consumer"])
                    if isinstance(c, str) and c.strip()
                ],
                "reason": str(raw.get("reason") or prev_base.get("reason") or ""),
                "depends_on": [
                    str(d) for d in (raw.get("depends_on") or prev_base.get("depends_on") or [])
                    if isinstance(d, str) and d.strip()
                ],
                "sources": sources,
                "first_seen_utc": str(prev_base.get("first_seen_utc") or now),
                "last_seen_utc": now,
                "transferred_at_utc": now,
            }
            if item_id not in transferred_ids:
                transferred_ids.append(item_id)
            changed = True

        after_open_ids = {
            k for k, v in store.items() if str(v.get("status") or "open").strip().lower() not in {"resolved", "closed", "done"}
        }
        dropped = before_open_ids - after_open_ids
        if dropped:
            raise RuntimeError(f"Backlog custody transfer would drop open item(s): {sorted(dropped)}")

        if changed:
            payload: dict[str, Any] = {
                **data,
                "schema_version": data.get("schema_version") or INTEGRATION_BACKLOG_SCHEMA_VERSION,
                "owner_scope": "org",
                "updated_at_utc": now,
                "entry_count": len(store),
                "open_count": len(after_open_ids),
                "entries": store,
            }
            _atomic_write_json(backlog_path, payload)

    return {
        "ok": True,
        "path": str(backlog_path),
        "transferred_count": len(transferred_ids),
        "transferred_item_ids": transferred_ids,
        "preserved_open_count": len(after_open_ids),
        "total_entry_count": len(store),
        "successor_owner": new_owner,
    }


def _classify_five_state_outcome(
    evidence: Mapping[str, Any],
    *,
    rolled_back: bool,
) -> str:
    """Emit canonical 5-state verified outcome classification (#3396)."""
    if rolled_back or evidence.get("rolled_back") is True:
        return "ROLLED_BACK"
    if evidence.get("outcome_verified") is not True:
        return "UNVERIFIED_RETIREMENT_ONLY"
    verdict = str(evidence.get("verifier_verdict") or "").strip().upper()
    if verdict in {"CONTESTED", "INCONCLUSIVE", "NEEDS_WITNESS"}:
        return "CONTESTED_OR_INCONCLUSIVE"
    if evidence.get("verified_pass") is True:
        return "VERIFIED_PASS"
    return "VERIFIED_FAIL"


def _resolve_semantic_task_family(
    *,
    card: Mapping[str, Any],
    pre_dispatch_binding: Mapping[str, Any] | None = None,
    squad_overlay: Mapping[str, Any] | None = None,
    ctx: Mapping[str, Any],
    done_data: Mapping[str, Any] | None,
    owned_globs: Any,
    role_val: str,
    resolved_wave_id: str,
) -> str:
    """Resolve a concrete non-'general', non-'*' semantic_task_family.

    Prefers trusted card/binding/overlay sources ahead of validated done_data.
    """
    for src in (card, pre_dispatch_binding or {}, squad_overlay or {}, ctx, done_data or {}):
        for key in ("semantic_task_family", "task_family"):
            raw = str(src.get(key) or "").strip()
            if raw and raw.lower() not in {"general", "*"}:
                return raw

    if isinstance(owned_globs, str):
        globs_list = [owned_globs]
    elif isinstance(owned_globs, Sequence):
        globs_list = [str(g or "").strip() for g in owned_globs]
    else:
        globs_list = []

    skip_segments = {"", ".", "..", "*", "**", "fractalpus", "src", "lib", "tests", "test"}
    for raw_glob in globs_list:
        norm = raw_glob.replace("\\", "/").strip("/")
        for seg in norm.split("/"):
            clean = seg.strip().lower()
            if clean and clean not in skip_segments and "*" not in clean and "?" not in clean:
                return clean.split(".")[0] or clean

    wave_clean = str(resolved_wave_id or "").strip()
    if wave_clean and wave_clean.lower() not in {"general", "*"}:
        return wave_clean

    role_clean = str(role_val or "builder").strip().lower() or "builder"
    return f"{role_clean}_task"


def _resolve_role_outcome_attribution(
    *,
    card: Mapping[str, Any],
    pre_dispatch_binding: Mapping[str, Any],
    squad_overlay: Mapping[str, Any],
    ctx: Mapping[str, Any],
    done_data: Mapping[str, Any] | None,
    owned_globs: Any,
    role_val: str,
    level_val: str,
    slot: str,
    resolved_wave_id: str,
) -> dict[str, Any]:
    """Resolve concrete attribution fields for RoleOutcomeEventV1 before emission.

    - Preserves explicit persona ``position_slot`` (e.g. ``a_1``, ``a_2``) independently
      of the operational shift ``slot`` (e.g. ``l3_test``).
    - Does NOT fabricate ``builder:builder-base`` / ``builder-squad`` for an unattributed
      ``(builder, general)`` or ``(worker, general)`` lane with no real assignment/card.
    """
    semantic_task_family = _resolve_semantic_task_family(
        card=card,
        pre_dispatch_binding=pre_dispatch_binding,
        squad_overlay=squad_overlay,
        ctx=ctx,
        done_data=done_data,
        owned_globs=owned_globs,
        role_val=role_val,
        resolved_wave_id=resolved_wave_id,
    )

    explicit_overlay_ids = [
        str(x).strip()
        for x in (
            card.get("overlay_ids")
            or pre_dispatch_binding.get("overlay_ids")
            or squad_overlay.get("overlay_ids")
            or ctx.get("overlay_ids")
            or ()
        )
        if str(x).strip() and str(x).strip() != "*"
    ]
    explicit_overlay_id = str(
        card.get("overlay_id")
        or pre_dispatch_binding.get("overlay_id")
        or squad_overlay.get("overlay_id")
        or ctx.get("overlay_id")
        or ""
    ).strip()
    if explicit_overlay_id == "*":
        explicit_overlay_id = ""
    if not explicit_overlay_id and explicit_overlay_ids:
        explicit_overlay_id = explicit_overlay_ids[0]

    explicit_squad_id = (
        str(card.get("squad_id") or "").strip()
        or str(pre_dispatch_binding.get("squad_chemistry_id") or pre_dispatch_binding.get("squad_id") or "").strip()
        or str(squad_overlay.get("squad_id") or "").strip()
        or str(ctx.get("squad_id") or "").strip()
    )
    if explicit_squad_id == "*":
        explicit_squad_id = ""

    explicit_persona_pair_id = (
        str(card.get("persona_pair_id") or "").strip()
        or str(pre_dispatch_binding.get("persona_pair_id") or "").strip()
        or str(squad_overlay.get("persona_pair_id") or "").strip()
        or str(ctx.get("persona_pair_id") or "").strip()
    )
    if explicit_persona_pair_id == "*":
        explicit_persona_pair_id = ""

    # Preserve explicit persona seat (a_1 / a_2) independently of operational shift slot.
    explicit_position_slot = (
        str(card.get("position_slot") or "").strip()
        or str(pre_dispatch_binding.get("position_slot") or "").strip()
        or str(squad_overlay.get("position_slot") or "").strip()
        or str(ctx.get("position_slot") or "").strip()
        or str((done_data or {}).get("position_slot") or "").strip()
    )
    if explicit_position_slot == "*":
        explicit_position_slot = ""

    raw_task_family = ""
    for src in (card, pre_dispatch_binding, squad_overlay, ctx, done_data or {}):
        cand = str(src.get("semantic_task_family") or src.get("task_family") or "").strip().lower()
        if cand:
            raw_task_family = cand
            break

    role_norm = str(role_val or "").strip().lower()
    is_placebo = bool(
        card.get("is_placebo") is True
        or ctx.get("is_placebo") is True
        or pre_dispatch_binding.get("is_placebo") is True
        or squad_overlay.get("is_placebo") is True
        or (done_data or {}).get("is_placebo") is True
        or str(
            card.get("selection_arm")
            or ctx.get("selection_arm")
            or pre_dispatch_binding.get("selection_arm")
            or ""
        ).strip().lower()
        == "placebo"
        or explicit_persona_pair_id.strip().lower() == "placebo"
    )
    has_real_assignment = bool(
        explicit_overlay_id
        or explicit_squad_id
        or explicit_persona_pair_id
        or explicit_position_slot
    )
    is_unattributed_laundered = (
        not is_placebo
        and not has_real_assignment
        and (role_norm, raw_task_family) in {("builder", "general"), ("worker", "general")}
    )

    if is_unattributed_laundered:
        return {
            "persona_pair_id": "",
            "position_slot": "",
            "overlay_id": "",
            "overlay_ids": (),
            "squad_id": "",
            "semantic_task_family": raw_task_family or semantic_task_family,
            "is_placebo": False,
        }

    overlay_id = explicit_overlay_id or f"{role_val}-base"
    overlay_ids = explicit_overlay_ids or [overlay_id]
    squad_id = explicit_squad_id or f"{role_val}-squad"
    position_slot = (
        explicit_position_slot
        or str(slot or "").strip()
        or str(card.get("slot") or "").strip()
        or str(ctx.get("slot") or "").strip()
        or str(level_val or "").strip().lower()
        or "a_1"
    )
    if position_slot == "*":
        position_slot = "a_1"
    persona_pair_id = (
        "placebo"
        if is_placebo and not explicit_persona_pair_id
        else (explicit_persona_pair_id or f"{role_val}:{overlay_id}")
    )

    return {
        "persona_pair_id": persona_pair_id,
        "position_slot": position_slot,
        "overlay_id": overlay_id,
        "overlay_ids": tuple(overlay_ids),
        "squad_id": squad_id,
        "semantic_task_family": semantic_task_family,
        "is_placebo": is_placebo,
    }


def _has_utilization_veto(*sources: Any) -> bool:
    """Return True if any top-level or nested source records utilized_behavior_verified=False."""
    nested_keys = (
        "done_sentinel_data",
        "outcome_evidence",
        "attribution",
        "utilization",
        "verification",
        "metadata",
        "pre_dispatch_binding",
        "squad_overlay",
    )
    queue: list[Mapping[str, Any]] = [s for s in sources if isinstance(s, Mapping)]
    seen: set[int] = set()
    while queue:
        cur = queue.pop()
        obj_id = id(cur)
        if obj_id in seen:
            continue
        seen.add(obj_id)
        if cur.get("utilized_behavior_verified") is False:
            return True
        for k in nested_keys:
            sub = cur.get(k)
            if isinstance(sub, Mapping):
                queue.append(sub)
    return False


def _record_active_bai_and_specialist_memory_on_retire(
    *,
    target_ops: pathlib.Path,
    cid: str,
    role_val: str,
    gear_val: str,
    task_family: str,
    overlay_ids: list[str],
    squad_id: str,
    hat_ids: list[str],
    specialist_id: str,
    evidence: Mapping[str, Any],
    five_state: str,
    persona_pair_id: str = "",
    position_slot: str = "",
    is_placebo: bool = False,
    utilized_behavior_verified: bool = True,
    attribution_rejected: bool = False,
    observation_id: str = "",
) -> dict[str, Any]:
    """Forward specialist/persona/placebo identity to ONE live ACTIVE NormalMixtureBAIRacer + specialist_memory.

    Strictly zero SHADOW_EVAL mode: updates the single persisted ACTIVE racer directly
    under a cross-process file lock so concurrent retirements cannot lose observations.
    """
    out: dict[str, Any] = {
        "bai_racer_mode": "ACTIVE",
        "bai_racer_updated": False,
        "specialist_memory_recorded": False,
        "overlay_ids": list(overlay_ids),
        "squad_id": squad_id,
        "hat_ids": list(hat_ids),
        "specialist_id": specialist_id,
        "task_family": task_family,
    }
    if not target_ops.exists():
        return out
    if not utilized_behavior_verified or _has_utilization_veto(evidence):
        out["bai_racer_skipped_reason"] = "utilized_behavior_vetoed"
        return out
    if attribution_rejected and not is_placebo:
        out["bai_racer_skipped_reason"] = "attribution_rejected"
        return out

    eff_reward = float(evidence.get("reward_scalar") or (1.0 if five_state == "VERIFIED_PASS" else 0.0))
    fallback_arm = f"{specialist_id}|{','.join(overlay_ids) or 'base'}|{gear_val or 'active'}"

    # 1. Single live ACTIVE NormalMixtureBAIRacer (zero SHADOW_EVAL) under cross-process lock
    if evidence.get("outcome_verified") is True or five_state == "ROLLED_BACK":
        try:
            from fractalpus.specialization.bai_racing import (
                DEFAULT_PLACEBO_ARM_ID,
                NormalMixtureBAIRacer,
                format_bai_arm_key,
            )

            eff_slot = str(position_slot or "").strip().lower() or "a_2"
            eff_fam = str(task_family or "").strip().lower()
            if is_placebo or str(persona_pair_id or "").strip().lower() == "placebo":
                if eff_fam and eff_fam not in {"general", "placebo", "*"}:
                    eff_arm = format_bai_arm_key("+++++__+++++", eff_slot, eff_fam)
                else:
                    eff_arm = DEFAULT_PLACEBO_ARM_ID
            else:
                try:
                    eff_arm = format_bai_arm_key(persona_pair_id, position_slot, task_family)
                except ValueError:
                    eff_arm = fallback_arm

            neg_ledger_path = target_ops / "specialization" / "negative_ledger.jsonl"
            racer_path = target_ops / "specialization" / "bai_racer_state.json"
            racer_path.parent.mkdir(parents=True, exist_ok=True)
            obs_id = str(observation_id or f"retire:{cid}").strip()

            def _create_fresh() -> NormalMixtureBAIRacer:
                return NormalMixtureBAIRacer(
                    arm_ids=(eff_arm,),
                    enforce_placebo=True,
                    placebo_arm_id=DEFAULT_PLACEBO_ARM_ID,
                    negative_ledger_path=neg_ledger_path,
                )

            def _apply_observation(racer: NormalMixtureBAIRacer) -> dict[str, Any]:
                racer.enforce_placebo = True
                racer.placebo_arm_id = racer.placebo_arm_id or DEFAULT_PLACEBO_ARM_ID
                racer.negative_ledger_path = neg_ledger_path
                racer.register_arm(racer.placebo_arm_id)
                racer.register_arm(eff_arm)
                return racer.record(eff_arm, eff_reward, observation_id=obs_id)

            racer, _rec_res = NormalMixtureBAIRacer.update_atomic(
                racer_path,
                _apply_observation,
                create_if_missing=_create_fresh,
            )
            out["bai_racer_updated"] = True
            out["bai_arm_id"] = eff_arm
            out["bai_racer_path"] = str(racer_path)
            out["placebo_arm_id"] = racer.placebo_arm_id
            out["enforce_placebo"] = True
            out["is_placebo_arm"] = bool(
                is_placebo
                or eff_arm == racer.placebo_arm_id
                or eff_arm.startswith("+++++__+++++|")
            )
        except Exception as exc:
            _log_degraded_hook("bai_racer_active", exc, ops_dir=target_ops)

    # 2. Persistent specialist_memory independent-uplift/anti-LARP receipt
    if evidence.get("outcome_verified") is True:
        try:
            from fractalpus.specialization.specialist_memory import record_lifecycle_receipt

            ev_refs: list[dict[str, Any]] = []
            if evidence.get("candidate_sha"):
                ev_refs.append({"commit_sha": str(evidence["candidate_sha"])})
            if evidence.get("pr_number"):
                ev_refs.append({"pr_number": int(evidence["pr_number"])})
            if not ev_refs:
                ev_refs.append({"verified_receipt": f"retire:{cid}:{five_state}"})
            mem_rcpt = record_lifecycle_receipt(
                specialist_id=specialist_id,
                base_role=role_val,
                status="PROPOSED",
                reason=f"retire:{five_state}:{task_family}:squad={squad_id}:hats={','.join(hat_ids)}:overlays={','.join(overlay_ids)}",
                evidence_refs=ev_refs,
                measured_delta=eff_reward,
                ops_dir=target_ops,
            )
            out["specialist_memory_recorded"] = mem_rcpt is not None
        except Exception as exc:
            _log_degraded_hook("specialist_memory", exc, ops_dir=target_ops)

    # 3. Live personality_chemistry trait evolution -> <ops_dir>/specialization/personas.jsonl (state='ACTIVE')
    # Gate strictly on decisive verified outcomes (VERIFIED_PASS / VERIFIED_FAIL / ROLLED_BACK);
    # defer UNVERIFIED_RETIREMENT_ONLY and CONTESTED_OR_INCONCLUSIVE without mutating persona history.
    out["persona_evolved"] = False
    _decisive_verified = five_state in {"VERIFIED_PASS", "VERIFIED_FAIL", "ROLLED_BACK"} and (
        evidence.get("outcome_verified") is True or five_state == "ROLLED_BACK"
    )
    if not _decisive_verified:
        out["persona_evolution_deferred_reason"] = f"non_decisive_outcome:{five_state}"
        return out
    try:
        from fractalpus.squads.personality_chemistry import (
            evolve_persona_from_signal,
            get_squad_chemistry,
            load_personas_from_jsonl,
        )
        from fractalpus.storage_io import file_lock

        personas_path = target_ops / "specialization" / "personas.jsonl"
        eff_squad = str(squad_id or "").strip() or (
            f"{role_val}-squad" if role_val else "polyglot-swe-squad"
        )
        chem = get_squad_chemistry(eff_squad)
        base_persona = next(
            (m for m in chem.members if m.callsign == chem.synthesizer_callsign),
            chem.members[0],
        )
        personas_path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(personas_path):
            if personas_path.is_file():
                try:
                    existing = load_personas_from_jsonl(store_path=personas_path)
                except Exception as load_exc:
                    _log_degraded_hook(
                        "personality_chemistry.retire_evolve",
                        load_exc,
                        ops_dir=target_ops,
                    )
                    out["persona_evolution_aborted_reason"] = (
                        f"malformed_history:{type(load_exc).__name__}"
                    )
                    return out
                for prev in reversed(existing):
                    if prev.persona_id == base_persona.persona_id:
                        base_persona = prev
                        break
            outcome_passed = five_state == "VERIFIED_PASS"
            feedback_summary = (
                f"retire {five_state} for {task_family or 'general'} "
                f"(role={role_val or 'builder'}, gear={gear_val or 'active'})"
            )
            evolved = evolve_persona_from_signal(
                base_persona,
                signal_kind=f"retire_{five_state.lower()}",
                feedback_summary=feedback_summary,
                outcome_passed=outcome_passed,
                store_path=personas_path,
            )
        out["persona_evolved"] = True
        out["persona_id"] = evolved.persona_id
        out["persona_generation"] = evolved.generation
        out["persona_state"] = evolved.state
        out["personas_path"] = str(personas_path)
    except Exception as exc:
        _log_degraded_hook("personality_chemistry.retire_evolve", exc, ops_dir=target_ops)
    return out


def _emit_critical_resynthesis_envelope_if_needed(
    *,
    target_ops: pathlib.Path,
    cid: str,
    level_val: str,
    card: Mapping[str, Any],
    ctx: Mapping[str, Any],
    done_data: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Emit parent-owned CRITICAL_RESYNTHESIS_REQUIRED envelope at L2/L3 without spawning L4+."""
    norm_level = str(level_val or "").strip().upper()
    if norm_level not in {"L2", "L3"}:
        return None
    sources: list[Mapping[str, Any]] = []
    if isinstance(done_data, Mapping):
        sources.append(done_data)
    sources.append(card)
    sources.append(ctx)

    finding: dict[str, Any] | None = None
    for src in sources:
        for key in ("critical_discovery", "p0_security_discovery", "impossibility_discovery"):
            raw = src.get(key)
            if isinstance(raw, Mapping) and raw.get("resolved") is not True:
                sev = str(raw.get("severity") or "P0").strip().upper()
                if sev in {"P0", "P1"}:
                    finding = {
                        "severity": sev,
                        "discovery_kind": str(raw.get("kind") or key),
                        "summary": str(raw.get("summary") or raw.get("detail") or key),
                        "evidence_ref": str(raw.get("evidence_ref") or ""),
                    }
                    break
        if finding is not None:
            break
        if str(src.get("severity") or "").strip().upper() in {"P0", "P1"} and src.get("unresolved") is True:
            finding = {
                "severity": str(src.get("severity")).strip().upper(),
                "discovery_kind": str(src.get("discovery_kind") or "security_or_impossibility"),
                "summary": str(src.get("summary") or src.get("blocker") or "unresolved critical finding"),
                "evidence_ref": str(src.get("evidence_ref") or ""),
            }
            break

    if finding is None:
        return None

    parent_cid = str(
        card.get("parent_conversation_id")
        or ctx.get("parent_conversation_id")
        or ""
    ).strip()
    envelope: dict[str, Any] = {
        "schema_version": "CriticalResynthesisEnvelopeV1",
        "envelope_type": "CRITICAL_RESYNTHESIS_REQUIRED",
        "timestamp_utc": _utc_now_iso(),
        "conversation_id": cid,
        "parent_conversation_id": parent_cid,
        "level": norm_level,
        "spawn_l4_forbidden": True,
        "action_required": "parent_sibling_resynthesis",
        **finding,
    }
    if target_ops.exists():
        env_path = target_ops / "critical_resynthesis_envelopes.jsonl"
        try:
            env_path.parent.mkdir(parents=True, exist_ok=True)
            with env_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(envelope, sort_keys=True, ensure_ascii=False) + "\n")
        except OSError:
            pass
    return envelope


def _emit_retire_ss31_reopen_witness_hooks(
    *,
    target_ops: pathlib.Path,
    repo_root: pathlib.Path,
    cid: str,
    five_state: str,
    task_family: str,
    card: Mapping[str, Any],
    ctx: Mapping[str, Any],
    evidence: Mapping[str, Any],
) -> dict[str, Any]:
    """Emit SS-31 intervention credit (#3309), reopen_radar (#3249), and blind_witness (#3254)."""
    summary: dict[str, Any] = {
        "ss31_recorded_count": 0,
        "reopen_radar_registered": 0,
        "blind_witness_requested": False,
    }
    if not target_ops.exists():
        return summary

    # 1. SS-31 intervention credit (#3309)
    warnings = card.get("warnings") or ctx.get("warnings") or ()
    if isinstance(warnings, Sequence) and not isinstance(warnings, (str, bytes)) and warnings:
        try:
            from fractalpus.routing.intervention_credit import (
                on_lane_retire_record_intervention_credit,
            )

            outcome_label = "pass" if five_state == "VERIFIED_PASS" else (
                "rollback" if five_state == "ROLLED_BACK" else "fail"
            )
            ic_res = on_lane_retire_record_intervention_credit(
                lane_cid=cid,
                outcome=outcome_label,
                warnings=[w for w in warnings if isinstance(w, Mapping)],
                context={"task_family": task_family, "outcome_state": five_state},
                ops_dir=target_ops,
            )
            summary["ss31_recorded_count"] = int(ic_res.get("recorded_count") or 0)
        except Exception as exc:
            _log_degraded_hook("ss31_intervention_credit", exc, ops_dir=target_ops)

    # 2. reopen_radar candidates (#3249)
    reopen_cands = card.get("reopen_candidates") or ctx.get("reopen_candidates") or ()
    if isinstance(reopen_cands, Sequence) and not isinstance(reopen_cands, (str, bytes)) and reopen_cands:
        try:
            from fractalpus.reopen_radar.registry import ReopenRadarRegistry

            reg = ReopenRadarRegistry(repo_root=repo_root)
            for idx, raw_c in enumerate(reopen_cands):
                if not isinstance(raw_c, Mapping):
                    continue
                claim = str(raw_c.get("claim") or raw_c.get("title") or raw_c.get("summary") or "").strip()
                if not claim:
                    continue
                hyp_id = str(raw_c.get("hypothesis_id") or f"retire-{cid[:8]}-{idx}").strip()
                reg.register(
                    hypothesis_id=hyp_id,
                    title=claim[:120],
                    description=str(raw_c.get("description") or claim),
                    tags=tuple(str(t) for t in (raw_c.get("domain_tags") or raw_c.get("tags") or (task_family,)) if str(t).strip()),
                    affected_globs=tuple(str(g) for g in (raw_c.get("affected_globs") or ()) if str(g).strip()),
                    reason_deferred=str(raw_c.get("reason_deferred") or f"retire:{five_state}"),
                    proposed_wave_action=str(raw_c.get("proposed_wave_action") or "re-evaluate"),
                    metadata={"source_ref": f"retire:{cid}", "task_family": task_family},
                )
                summary["reopen_radar_registered"] += 1
        except Exception as exc:
            _log_degraded_hook("reopen_radar", exc, ops_dir=target_ops)

    # 3. blind_witness eval requests (#3254)
    want_witness = bool(
        card.get("blind_witness_requested")
        or ctx.get("blind_witness_requested")
        or five_state == "CONTESTED_OR_INCONCLUSIVE"
    )
    if want_witness:
        req_payload = {
            "schema_version": "BlindWitnessRequestV1",
            "timestamp_utc": _utc_now_iso(),
            "conversation_id": cid,
            "task_family": task_family,
            "outcome_state": five_state,
            "pr_number": evidence.get("pr_number"),
            "candidate_sha": str(evidence.get("candidate_sha") or ""),
            "verifier_verdict": str(evidence.get("verifier_verdict") or ""),
        }
        try:
            bw_path = target_ops / "blind_witness_requests.jsonl"
            bw_path.parent.mkdir(parents=True, exist_ok=True)
            with bw_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(req_payload, sort_keys=True, ensure_ascii=False) + "\n")
            summary["blind_witness_requested"] = True
        except OSError as exc:
            _log_degraded_hook("blind_witness", exc, ops_dir=target_ops)

    return summary


def _extract_verified_outcome_evidence(
    card: dict[str, Any],
    ctx: dict[str, Any],
    rollback_flag: bool,
    *,
    conversation_id: str = "",
    slot: str = "",
) -> dict[str, Any]:
    """Strictly separate verified engineering outcomes from bare administrative retirement."""
    done_sentinel_data: dict[str, Any] | None = None
    expected_cid = str(
        conversation_id or ctx.get("conversation_id") or card.get("conversation_id") or ""
    ).strip()
    expected_slot = str(slot or ctx.get("slot") or card.get("slot") or "").strip()
    raw_done_path = ctx.get("done_sentinel") or card.get("done_sentinel")
    if isinstance(raw_done_path, (str, pathlib.Path)) and str(raw_done_path).strip():
        from fractalpus.bus_cells.packet_validate_cell import validate_json_packet

        done_path = pathlib.Path(raw_done_path)
        try:
            # Validation reads by path. Discard packets replaced during the two reads.
            before = done_path.stat()
            parsed_done = _read_json_dict_safe(done_path)
            if parsed_done and not validate_json_packet(
                done_path, "done", expected_cid=expected_cid, expected_slot=expected_slot
            ):
                after = done_path.stat()
                if (
                    os.path.samestat(before, after)
                    and before.st_size == after.st_size
                    and before.st_mtime_ns == after.st_mtime_ns
                ):
                    done_sentinel_data = parsed_done
        except (OSError, ValueError):
            # The validator also stats sibling cards and referenced deliverables.
            pass

    def _src_pr(src: dict[str, Any]) -> int | None:
        raw_pr = src.get("pr_number")
        if isinstance(raw_pr, int) and not isinstance(raw_pr, bool) and raw_pr > 0:
            return raw_pr
        return None

    def _src_sha(src: dict[str, Any]) -> str:
        for sha_key in ("candidate_sha", "commit_sha"):
            raw_sha = src.get(sha_key)
            if isinstance(raw_sha, str) and raw_sha.strip():
                return raw_sha.strip()
        return ""

    source_entries: list[tuple[dict[str, Any], int | None, str]] = []
    for container in (ctx, done_sentinel_data, card):
        if not isinstance(container, dict):
            continue
        c_pr = _src_pr(container)
        c_sha = _src_sha(container)
        for nested_key in ("outcome_evidence", "verified_outcome"):
            nested = container.get(nested_key)
            if isinstance(nested, dict):
                n_pr = _src_pr(nested)
                n_sha = _src_sha(nested)
                # A conflicting child must never establish the primary artifact.
                if c_pr is not None and nested.get("pr_number") is not None and n_pr != c_pr:
                    continue
                if c_sha and (n_sha or nested.get("candidate_sha") is not None) and n_sha != c_sha:
                    continue
                eff_pr = n_pr if n_pr is not None else c_pr
                eff_sha = n_sha or c_sha
                source_entries.append((nested, eff_pr, eff_sha))
        source_entries.append((container, c_pr, c_sha))

    # Establish primary artifact identity from the highest-priority source that declares one.
    pr_number: int | None = None
    candidate_sha = ""
    for _src, s_pr, s_sha in source_entries:
        if s_pr is not None or s_sha:
            pr_number = s_pr
            candidate_sha = s_sha
            break

    # Filter sources to those compatible with the primary artifact identity.
    # When both primary and source declare an artifact identity, require at least ONE
    # shared matching identity field (pr_number or candidate_sha) and zero conflicts so
    # unrelated artifacts (e.g. candidate_sha="other" vs pr_number=123) cannot be combined.
    compatible_sources: list[dict[str, Any]] = []
    for src, s_pr, s_sha in source_entries:
        src_has_identity = s_pr is not None or bool(s_sha)
        primary_has_identity = pr_number is not None or bool(candidate_sha)
        if src_has_identity and primary_has_identity:
            if pr_number is not None and s_pr is not None and s_pr != pr_number:
                continue
            if candidate_sha and s_sha and s_sha != candidate_sha:
                continue
            shares_pr = pr_number is not None and s_pr is not None and s_pr == pr_number
            shares_sha = bool(candidate_sha) and bool(s_sha) and s_sha == candidate_sha
            if not (shares_pr or shares_sha):
                continue
            if pr_number is None and s_pr is not None:
                pr_number = s_pr
            if not candidate_sha and s_sha:
                candidate_sha = s_sha
        compatible_sources.append(src)

    # A positive child must never mask an explicit veto for the same artifact.
    def _verified_flag(key: str) -> bool | None:
        flags = [src[key] for src in compatible_sources if isinstance(src.get(key), bool)]
        return all(flags) if flags else None

    engineering_rolled_back = any(src.get("rolled_back") is True for src in compatible_sources)
    effective_rolled_back = bool(rollback_flag) or engineering_rolled_back

    if _verified_flag("outcome_verified") is False or any(
        src.get("retirement_only") is True for src in compatible_sources
    ):
        return {
            "outcome_verified": False,
            "retirement_only": True,
            "pr_number": pr_number,
            "candidate_sha": candidate_sha,
            "ci_passed": False,
            "first_pass_ci": False,
            "merged": False,
            "first_pass_merge": False,
            "rolled_back": effective_rolled_back,
            "verifier_verdict": "",
            "independent_verifier_passed": False,
            "verified_pass": False,
            "reward_scalar": 0.0,
            "verified_non_pr_outcome": False,
            "operational_credit": 0.0,
            "decision_effect_state": "UNVERIFIED",
            "decision_effect_enforced": False,
            "decision_effect_gate_failures": [],
            "done_sentinel_data": done_sentinel_data,
        }

    ci_passed = _verified_flag("ci_passed")
    explicit_first_pass_ci = _verified_flag("first_pass_ci")
    if ci_passed is None and explicit_first_pass_ci is not None:
        ci_passed = explicit_first_pass_ci

    merged = _verified_flag("merged")
    explicit_first_pass_merge = _verified_flag("first_pass_merge")
    if merged is None and explicit_first_pass_merge is not None:
        merged = explicit_first_pass_merge

    verdicts: set[str] = set()
    non_pr_receipt = False
    for src in compatible_sources:
        verdicts.add(str(src.get("verifier_verdict") or "").strip().upper())
        raw_non_pr = src.get("verified_non_pr_outcome")
        if raw_non_pr is True:
            non_pr_receipt = True
        elif isinstance(raw_non_pr, dict):
            for key in ("verdict", "verifier_verdict"):
                nv = str(raw_non_pr.get(key) or "").strip().upper()
                if nv in {"PASS", "FAIL"}:
                    non_pr_receipt = True
                    verdicts.add(nv)

    verifier_verdict = "FAIL" if "FAIL" in verdicts else "PASS" if "PASS" in verdicts else ""
    verified_non_pr_outcome = non_pr_receipt and bool(verifier_verdict)
    independent_verifier_passed = _verified_flag("independent_verifier_passed")
    if verifier_verdict == "FAIL":
        independent_verifier_passed = False
    elif verifier_verdict == "PASS" and independent_verifier_passed is None:
        independent_verifier_passed = True

    has_explicit_verification = (
        ci_passed is not None
        or merged is not None
        or independent_verifier_passed is not None
        or verifier_verdict in {"PASS", "FAIL"}
        or (engineering_rolled_back and (pr_number is not None or bool(candidate_sha)))
    )
    has_artifact_binding = (
        pr_number is not None
        or bool(candidate_sha)
        or verified_non_pr_outcome
    )
    outcome_verified = bool(has_explicit_verification and has_artifact_binding)

    if not outcome_verified:
        return {
            "outcome_verified": False,
            "retirement_only": True,
            "pr_number": pr_number,
            "candidate_sha": candidate_sha,
            "ci_passed": False,
            "first_pass_ci": False,
            "merged": False,
            "first_pass_merge": False,
            "rolled_back": effective_rolled_back,
            "verifier_verdict": verifier_verdict,
            "independent_verifier_passed": False,
            "verified_pass": False,
            "reward_scalar": 0.0,
            "verified_non_pr_outcome": False,
            "operational_credit": 0.0,
            "decision_effect_state": "UNVERIFIED",
            "decision_effect_enforced": False,
            "decision_effect_gate_failures": [],
            "ci_evaluated": False,
            "verifier_evaluated": False,
            "predicted_prob": _extract_predicted_defect_prob(compatible_sources),
            "done_sentinel_data": done_sentinel_data,
        }

    merged_out = bool(merged is True)
    first_pass_merge_out = (
        explicit_first_pass_merge if explicit_first_pass_merge is not None else merged_out
    )
    ci_out = bool(ci_passed is True)
    first_pass_ci_out = (
        explicit_first_pass_ci if explicit_first_pass_ci is not None else ci_out
    )
    iv_out = bool(independent_verifier_passed is True)
    # A retry may merge after first-pass CI failure. An explicit verifier
    # rejection still defeats both merge and non-PR credit.
    non_pr_success = verified_non_pr_outcome and iv_out and ci_passed is not False
    decision_info = _evaluate_retire_decision_effect(
        compatible_sources,
        merged_out=merged_out,
        rolled_back=effective_rolled_back,
    )
    verified_success = (
        not effective_rolled_back
        and independent_verifier_passed is not False
        and _verified_flag("verified_pass") is not False
        and (merged_out or non_pr_success)
        and (not decision_info["decision_effect_enforced"] or decision_info["operational_credit"] > 0.0)
    )
    return {
        "outcome_verified": True,
        "retirement_only": False,
        "pr_number": pr_number,
        "candidate_sha": candidate_sha,
        "ci_passed": ci_out,
        "first_pass_ci": first_pass_ci_out,
        "merged": merged_out,
        "first_pass_merge": first_pass_merge_out,
        "rolled_back": effective_rolled_back,
        "verifier_verdict": verifier_verdict,
        "independent_verifier_passed": iv_out,
        "verified_pass": verified_success,
        "reward_scalar": 1.0 if verified_success else 0.0,
        "verified_non_pr_outcome": verified_non_pr_outcome,
        "operational_credit": decision_info["operational_credit"],
        "decision_effect_state": decision_info["decision_effect_state"],
        "decision_effect_enforced": decision_info["decision_effect_enforced"],
        "decision_effect_gate_failures": decision_info["decision_effect_gate_failures"],
        "ci_evaluated": (ci_passed is not None or explicit_first_pass_ci is not None),
        "verifier_evaluated": (independent_verifier_passed is not None or bool(verifier_verdict)),
        "predicted_prob": _extract_predicted_defect_prob(compatible_sources),
        "done_sentinel_data": done_sentinel_data,
    }


def _should_skip_auto_reap(args: argparse.Namespace) -> bool:
    if getattr(args, "reap_orphans", True) is False:
        return True
    raw_env = os.environ.get("FRACTALPUS_SKIP_AUTO_REAP", "").strip().lower()
    return raw_env in ("1", "true", "yes", "on")


def _update_thompson_bandit_on_retire(
    *,
    target_ops: pathlib.Path,
    repo_root: pathlib.Path,
    shift_records: list[dict[str, Any]],
) -> int:
    """Update ContextualThompsonBandit posteriors and persist to routing/thompson_state.json."""
    if not shift_records or not target_ops.exists():
        return 0
    from fractalpus.routing.thompson_bandit import (
        BANDIT_GEARS,
        BanditObservation,
        ContextualThompsonBandit,
        infer_repo_stack,
        measured_cost,
        normalize_complexity_bucket,
    )

    state_path = target_ops / "routing" / "thompson_state.json"
    prev_state = _read_json_dict_safe(state_path)
    prev_obs_count = int(prev_state.get("observation_count") or 0)

    # Feed failed appends through the same keyed replay as durable tier rows.
    # This also recovers the previous gear for a correction with unknown gear.
    bandit = ContextualThompsonBandit()
    bandit.ingest_ops_dir(
        target_ops, unwritten=[rec for rec in shift_records if rec.get("tier_written") is False]
    )
    if bandit.read_errors:
        _log_degraded_hook("thompson_replay", bandit.read_errors[0], ops_dir=target_ops)
        return 0
    updates = 0
    for rec in shift_records:
        if not bool(rec.get("outcome_verified", False)):
            continue
        raw_gear = str(rec.get("active_gear") or "").strip().lower()
        if raw_gear not in BANDIT_GEARS:
            continue
        gear = raw_gear
        cid_str = str(rec.get("conversation_id") or "").strip()
        if cid_str and cid_str in bandit._ingested_conv_source:
            # Replay already applied an observation or an authoritative retraction.
            continue
        owned_globs = rec.get("owned_globs")
        repo_stack = rec.get("repo_stack") or infer_repo_stack(owned_globs=owned_globs, cwd=repo_root)
        complexity_bucket = normalize_complexity_bucket(
            rec.get("complexity_bucket") or rec.get("risk_tier") or gear
        )
        causal_ok = not (
            rec.get("decision_effect_enforced") is True
            and float(rec.get("operational_credit") or 0.0) <= 0.0
        )
        obs = BanditObservation(
            gear=gear,
            level=str(rec.get("level") or "L2"),
            role=str(rec.get("role") or "coordinator"),
            complexity_bucket=complexity_bucket,
            repo_stack=repo_stack,
            pass_at_1=bool(rec.get("passed", False)) and not rec.get("rolled_back") and causal_ok,
            cost_usd=measured_cost(rec),
            latency_s=rec.get("latency_s"),
            source="retire_hook",
            conversation_id=cid_str or None,
            budget_reservation_id=str(rec.get("budget_reservation_id") or "") or None,
        )
        bandit.observe(obs)
        if cid_str:
            bandit.ingested_conversation_ids.add(cid_str)
        updates += 1

    serialized_posteriors: dict[str, dict[str, Any]] = {}
    for ctx_key, bucket in bandit._posteriors.items():
        serialized_posteriors[ctx_key.as_str()] = {
            g: post.to_dict() for g, post in bucket.items()
        }

    total_obs = int(bandit._total_observations)
    # Replay can reverse a win without adding a pull, or retract the last pull.
    if (
        updates == 0
        and total_obs == prev_obs_count
        and serialized_posteriors == prev_state.get("posteriors", {})
        and bandit.pending_tier_outcomes == prev_state.get("pending_tier_outcomes", {})
    ):
        return 0
    effective_updates = updates if updates > 0 else max(0, total_obs - prev_obs_count)
    payload = {
        "schema_version": "1.0",
        "updated_utc": _utc_now_iso(),
        "observation_count": total_obs,
        "total_bandit_observations": total_obs,
        "last_updates": effective_updates,
        "posteriors": serialized_posteriors,
        "pending_tier_outcomes": bandit.pending_tier_outcomes,
    }
    _atomic_write_json_local(state_path, payload)
    return effective_updates


def _update_pareto_bandit_on_retire(
    *,
    target_ops: pathlib.Path,
    shift_records: list[dict[str, Any]],
) -> int:
    """Update ParetoBandit with retired shift outcomes and persist to routing/pareto_bandit_state.json."""
    if not shift_records or not target_ops.exists():
        return 0
    from fractalpus.economics.pareto_bandit import ArmSpec, ParetoBandit
    from fractalpus.routing.thompson_bandit import measured_cost, tier_outcome_rows

    state_path = target_ops / "routing" / "pareto_bandit_state.json"
    pb = ParetoBandit()

    # Rebuild ParetoBandit from deduplicated latest-per-conversation verified outcomes
    # so rollback corrections supersede earlier successes instead of double-counting pulls/spend.
    canonical_by_cid: dict[str, dict[str, Any]] = {}
    unkeyed_verified: list[dict[str, Any]] = []
    try:
        history, _ = tier_outcome_rows(target_ops)
    except (OSError, UnicodeError):
        return 0

    fresh = [
        rec for rec in shift_records
        if rec.get("outcome_verified") is True and rec.get("retirement_only") is not True
    ]
    if not fresh:
        return 0
    history.extend(fresh)
    for rec in history:
        if rec.get("outcome_verified") is not True or rec.get("retirement_only") is True:
            continue
        rec_cid = str(rec.get("conversation_id") or "").strip()
        cost = measured_cost(rec)
        if cost is None and rec_cid in canonical_by_cid:
            cost = measured_cost(canonical_by_cid[rec_cid])
        if cost is not None:
            rec = {**rec, "actual_usd": cost}
        if rec_cid:
            canonical_by_cid[rec_cid] = rec
        else:
            unkeyed_verified.append(rec)

    dedup_records = list(canonical_by_cid.values()) + unkeyed_verified
    applied_records = 0
    for rec in dedup_records:
        try:
            if rec.get("rolled_back") is True:
                direct_reward = 0.0
            elif (
                rec.get("decision_effect_enforced") is True
                and float(rec.get("operational_credit") or 0.0) <= 0.0
            ):
                direct_reward = 0.0
            elif rec.get("reward_scalar") is not None and not isinstance(rec.get("reward_scalar"), bool):
                direct_reward = float(rec.get("reward_scalar"))
            else:
                direct_reward = 1.0 if bool(rec.get("passed", False)) else 0.0
            if not math.isfinite(direct_reward):
                continue
            raw_usd = rec.get("actual_usd")
            if raw_usd is None or isinstance(raw_usd, bool):
                cost_usd = 0.0
            else:
                cost_usd = float(raw_usd)
                if not math.isfinite(cost_usd) or cost_usd < 0.0:
                    continue
            raw_lat = rec.get("latency_s") if rec.get("latency_s") is not None else rec.get("wall_seconds")
            if raw_lat is None or isinstance(raw_lat, bool):
                latency_ms = None
            else:
                lat_val = float(raw_lat)
                if not math.isfinite(lat_val) or lat_val < 0.0:
                    continue
                latency_ms = lat_val * 1000.0
                if not math.isfinite(latency_ms):
                    continue
        except (TypeError, ValueError, OverflowError):
            # Quarantine malformed/overflowing historical measurements individually.
            continue

        model_val = str(rec.get("model") or "").strip()
        level_val = str(rec.get("level") or "L2").strip()
        gear_val = str(rec.get("active_gear") or "unknown").strip()
        arm_id = model_val or f"{level_val}:{gear_val}"
        if arm_id not in pb.arm_ids:
            pb.register_arm(ArmSpec(arm_id=arm_id))
        pb.update(
            arm_id,
            direct_reward=direct_reward,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
        )
        applied_records += 1

    if applied_records == 0:
        return 0

    updates = len(fresh)

    arms_out: dict[str, dict[str, Any]] = {}
    for arm_id in pb.arm_ids:
        m = pb.get_arm(arm_id)
        arms_out[arm_id] = {
            "direct_mean": round(m.direct_mean, 6),
            "direct_weight": round(m.direct_weight, 6),
            "cost_mean_usd": round(m.cost_mean_usd, 8),
            "cost_weight": round(m.cost_weight, 6),
            "latency_mean_ms": round(m.latency_mean_ms, 3),
            "latency_weight": round(m.latency_weight, 6),
            "n_pulls": int(m.n_pulls),
            "n_direct": int(m.n_direct),
        }

    payload = {
        "schema_version": "1.0",
        "updated_utc": _utc_now_iso(),
        "total_steps": int(pb.total_steps),
        "total_spend_usd": round(pb.total_spend_usd, 8),
        "lambda_t": round(pb.lambda_t, 6),
        "arms": arms_out,
        "pareto_frontier": [pt.to_dict() for pt in pb.pareto_frontier()],
    }
    _atomic_write_json_local(state_path, payload)
    return updates


def _emit_cage_cal_telemetry_on_retire(
    *,
    target_ops: pathlib.Path,
    cid: str,
    card: dict[str, Any],
    ctx: dict[str, Any],
    passed_flag: bool,
) -> bool:
    """If voter/verifier records exist in card or ctx, run CAGE-Cal & append ledger receipt."""
    if not target_ops.exists():
        return False
    raw_voters = (
        card.get("voter_records")
        or card.get("voters")
        or card.get("verifier_votes")
        or ctx.get("voter_records")
        or ctx.get("voters")
    )
    if not isinstance(raw_voters, list) or not raw_voters:
        return False

    from fractalpus.economics.cage_cal import (
        CommunicationEdge,
        VoterRecord,
        debias_communication_graph,
        evaluate_apsm_round,
    )

    voters: list[VoterRecord] = []
    for idx, item in enumerate(raw_voters):
        if isinstance(item, VoterRecord):
            voters.append(item)
            continue
        if not isinstance(item, dict):
            continue
        vid = str(item.get("voter_id") or item.get("id") or f"voter_{idx}").strip()
        pre_v = str(item.get("pre_vote") or item.get("vote") or ("pass" if passed_flag else "fail")).strip()
        post_v = str(item.get("post_vote") or item.get("vote") or pre_v).strip()
        pre_c = float(item.get("pre_confidence", item.get("confidence", 0.7)) or 0.7)
        post_c = float(item.get("post_confidence", item.get("confidence", pre_c)) or pre_c)
        pre_c = max(0.0, min(1.0, pre_c))
        post_c = max(0.0, min(1.0, post_c))
        ev_refs = item.get("evidence_refs") or ()
        if isinstance(ev_refs, str):
            ev_refs = (ev_refs,)
        voters.append(
            VoterRecord(
                voter_id=vid,
                pre_vote=pre_v,
                pre_confidence=pre_c,
                post_vote=post_v,
                post_confidence=post_c,
                model_family=str(item.get("model_family") or "default"),
                rationale=str(item.get("rationale") or ""),
                evidence_refs=tuple(str(x) for x in ev_refs if str(x).strip()),
            )
        )
    if not voters:
        return False

    raw_edges = (
        card.get("communication_edges")
        or card.get("edges")
        or ctx.get("communication_edges")
        or ctx.get("edges")
        or []
    )
    edges: list[CommunicationEdge] = []
    if isinstance(raw_edges, list):
        for edge in raw_edges:
            if isinstance(edge, CommunicationEdge):
                edges.append(edge)
                continue
            if not isinstance(edge, dict):
                continue
            spk = str(edge.get("speaker") or "").strip()
            lst = str(edge.get("listener") or "").strip()
            if not spk or not lst:
                continue
            w = max(0.0, min(1.0, float(edge.get("influence_weight", 1.0) or 1.0)))
            ev_refs = edge.get("evidence_refs") or ()
            if isinstance(ev_refs, str):
                ev_refs = (ev_refs,)
            edges.append(
                CommunicationEdge(
                    speaker=spk,
                    listener=lst,
                    influence_weight=w,
                    evidence_refs=tuple(str(x) for x in ev_refs if str(x).strip()),
                    message=str(edge.get("message") or ""),
                )
            )

    debias_res = debias_communication_graph(voters, edges, use_jev=False)
    outcome_choice = str(
        card.get("audited_outcome")
        or ctx.get("audited_outcome")
        or ("pass" if passed_flag else "fail")
    ).strip() or "pass"
    apsm_report = evaluate_apsm_round(
        voters,
        outcome_choice,
        weights=debias_res.voter_weights,
    )

    ledger_path = target_ops / "routing" / "cage_cal_ledger.jsonl"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    receipt = {
        "schema_version": "1.0",
        "recorded_utc": _utc_now_iso(),
        "conversation_id": cid,
        "voter_count": len(voters),
        "raw_post_winner": debias_res.raw_post_winner,
        "debiased_winner": debias_res.debiased_winner,
        "sycophancy_alert": bool(debias_res.sycophancy_alert),
        "flip_cascade_ratio": round(debias_res.flip_cascade_ratio, 6),
        "effective_independent_voters": round(debias_res.effective_independent_voters, 6),
        "audited_outcome": apsm_report.audited_outcome,
        "collective_utility": apsm_report.collective_utility,
        "ipw_brier": round(apsm_report.ipw_brier.ipw_brier, 6),
        "hajek_ipw_brier": round(apsm_report.ipw_brier.hajek_ipw_brier, 6),
    }
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(receipt, sort_keys=True, ensure_ascii=False) + "\n")
    return True


def _run_amortized_speciation_and_evolve(
    *,
    repo_root: pathlib.Path,
    target_ops: pathlib.Path,
    retired_count: int,
    ctx: dict[str, Any],
) -> tuple[bool, bool]:
    """Run maybe_auto_evolve_store and bounded/amortized run_speciation_cycle."""
    auto_evolve_ran = False
    speciation_ran = False
    if not target_ops.exists() or retired_count <= 0:
        return auto_evolve_ran, speciation_ran

    stamp_path = target_ops / "specialization" / ".speciation_amortize.json"
    stamp = _read_json_dict_safe(stamp_path)
    now_epoch = time.time()
    last_epoch = float(stamp.get("last_run_epoch") or 0.0)
    pending_retires = int(stamp.get("retires_since_run") or 0) + retired_count
    force_spec = bool(ctx.get("force_speciation", False))
    should_run = (
        force_spec
        or last_epoch <= 0.0
        or (now_epoch - last_epoch) >= _SPECIATION_AMORTIZE_INTERVAL_S
        or pending_retires >= _SPECIATION_AMORTIZE_EVERY_N
    )
    if not should_run:
        try:
            _atomic_write_json_local(
                stamp_path,
                {
                    "last_run_epoch": last_epoch,
                    "last_run_utc": str(stamp.get("last_run_utc") or ""),
                    "retires_since_run": pending_retires,
                },
            )
        except Exception as exc:
            _log_degraded_hook("speciation_amortize_stamp", exc, ops_dir=target_ops)
        return auto_evolve_ran, speciation_ran

    try:
        from fractalpus.specialization import SpecializationStore
        from fractalpus.specialization.auto_evolver import maybe_auto_evolve_store

        spec_dir = target_ops / "specialization"
        try:
            store = SpecializationStore(
                spec_dir,
                resolve_worktree=False,
                auto_evolve=False,
                repo_root=repo_root,
            )
        except TypeError:
            store = SpecializationStore(spec_dir)
        ae_res = maybe_auto_evolve_store(store)
        auto_evolve_ran = ae_res is not None
    except Exception as exc:
        _log_degraded_hook("auto_evolver", exc, ops_dir=target_ops)

    try:
        from fractalpus.squads.speciation_engine import run_speciation_cycle

        run_speciation_cycle(repo_root, use_jev=False, persist=True)
        speciation_ran = True
        _atomic_write_json_local(
            stamp_path,
            {
                "last_run_epoch": now_epoch,
                "last_run_utc": _utc_now_iso(),
                "retires_since_run": 0,
            },
        )
    except Exception as exc:
        _log_degraded_hook("speciation_engine", exc, ops_dir=target_ops)

    return auto_evolve_ran, speciation_ran


def _cleanup_retired_worktree_pool(
    *,
    repo_root: pathlib.Path,
    retired_cids: list[str] | tuple[str, ...],
    slots: list[str] | tuple[str, ...] = (),
    cards: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    ops_dir: pathlib.Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any] | None:
    """Lazily clean up worktree pool lanes for retired conversations."""
    try:
        from fractalpus.bus.worktree_pool import cleanup_retired_lanes
    except ImportError:
        return None
    return cleanup_retired_lanes(
        repo_root,
        retired_cids=retired_cids,
        slots=slots,
        cards=cards,
        ops_dir=ops_dir,
        dry_run=dry_run,
    )


def _prune_retired_card_hints(conversation_ids: list[str] | tuple[str, ...]) -> int | None:
    """Lazily prune card hints cache entries for retired conversation IDs."""
    try:
        from fractalpus.infra.card_hints import prune_card_hints
    except ImportError:
        return None
    return prune_card_hints(conversation_ids)


def _is_expired_reservation_error(exc: BaseException) -> bool:
    """Return True when a reservation finalize error is solely due to EXPIRED state."""
    msg = str(exc)
    if "in state 'EXPIRED'" in msg or 'in state "EXPIRED"' in msg:
        return True
    return type(exc).__name__ == "ReservationStateError" and "EXPIRED" in msg


def _get_reservation_state_safe(budget_ledger: Any, res_id: str) -> str | None:
    """Best-effort read of a BudgetLedger reservation state without mutating or logging."""
    run_read = getattr(budget_ledger, "_run_read", None)
    if not callable(run_read):
        return None
    try:
        row = run_read(
            lambda conn: conn.execute(
                "SELECT state FROM reservations WHERE reservation_id = ?",
                (res_id,),
            ).fetchone()
        )
        if row is None:
            return None
        raw_state = row["state"] if isinstance(row, dict) or hasattr(row, "keys") else row[0]
        return str(raw_state or "").strip().upper() or None
    except Exception:
        return None


def _finalize_budget_reservation_on_retire(
    ob: Any,
    budget_ledger: Any,
    res_id: str,
    *,
    passed_flag: bool,
    actual_usd: float | None,
    rollback_flag: bool,
    target_ops: pathlib.Path,
) -> bool:
    """Finalize a launch budget reservation on retire, treating EXPIRED as a clean no-op."""
    if passed_flag and _get_reservation_state_safe(budget_ledger, res_id) == "EXPIRED":
        return True
    try:
        ob.budget_finalize_launch(
            budget_ledger,
            res_id,
            ok=passed_flag,
            actual_usd=actual_usd,
            reason="retired" if rollback_flag else "",
        )
        return True
    except Exception as exc:
        if _is_expired_reservation_error(exc):
            return True
        _log_degraded_hook("budget_finalize_launch", exc, ops_dir=target_ops)
        return False


def _run_post_retire_hooks(
    *,
    repo_root: pathlib.Path,
    ops_dir: pathlib.Path | None = None,
    wave_id: str | None = None,
    retired_cids: list[str] | None = None,
    slot: str = "",
    dry_run: bool = False,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Shared Trigger B post-retire hook called across ALL cmd_retire execution paths.

    Fail-open: never breaks retirement if .ops/ is absent or a hook fails.
    Owns BudgetLedger settlement (Fix D3), TierOutcomeLedgerEntryV1 emission,
    and RoleOutcomeEventV1 recording across single, --manifest, and --all-completed modes.
    """
    ob = resolve_org_bus()
    if dry_run:
        return {"ok": True, "skipped": "dry_run"}
    target_ops = ops_dir if ops_dir is not None else (repo_root / ".ops")
    ctx = dict(context or {})
    cids = [str(c).strip() for c in (retired_cids or ()) if str(c).strip()]
    rollback_flag = bool(ctx.get("rollback_budget", False))
    actual_usd_arg = ctx.get("actual_usd")
    if actual_usd_arg is None:
        actual_usd_arg = ctx.get("cost_usd")
    passed_flag = not rollback_flag
    explicit_res_id = str(ctx.get("reservation_id") or "").strip()
    shifts_dir_hint: pathlib.Path | None = None
    raw_sdir = str(ctx.get("shifts_dir") or "").strip()
    if raw_sdir:
        shifts_dir_hint = pathlib.Path(raw_sdir)

    result: dict[str, Any] = {
        "ok": True,
        "ops_dir": str(target_ops),
        "wave_id": wave_id,
        "retired_count": len(cids),
        "slot": slot,
        "budget_settled": [],
        "tier_outcomes_emitted": 0,
        "role_outcomes_emitted": 0,
        "thompson_updates": 0,
        "pareto_bandit_updates": 0,
        "causal_blame_records_emitted": 0,
        "brier_outcomes_emitted": 0,
        "backlog_transferred_count": 0,
        "cage_cal_entries": 0,
        "auto_evolve_ran": False,
        "speciation_ran": False,
    }

    if target_ops.exists() and ob._rsi_on_retire_closeout is not None:
        rsi_stamp_path = target_ops / ".rsi_retire_amortize.json"
        rsi_stamp = _read_json_dict_safe(rsi_stamp_path)
        rsi_now = time.time()
        rsi_last = float(rsi_stamp.get("last_run_epoch") or 0.0)
        rsi_pending = int(rsi_stamp.get("retires_since_run") or 0) + max(1, len(cids))
        force_rsi = bool(ctx.get("force_rsi", False))
        should_run_rsi = (
            force_rsi
            or rsi_last <= 0.0
            or (rsi_now - rsi_last) >= _RSI_AMORTIZE_INTERVAL_S
            or rsi_pending >= _RSI_AMORTIZE_EVERY_N
        )
        if should_run_rsi:
            try:
                result["rsi"] = ob._rsi_on_retire_closeout(
                    repo_root=repo_root,
                    ops_dir=target_ops,
                    wave_id=wave_id,
                )
                try:
                    _atomic_write_json_local(
                        rsi_stamp_path,
                        {
                            "last_run_epoch": rsi_now,
                            "last_run_utc": _utc_now_iso(),
                            "retires_since_run": 0,
                        },
                    )
                except Exception:
                    pass
            except Exception as exc:
                result["ok"] = False
                result["rsi_error"] = f"{type(exc).__name__}: {exc}"
                _log_degraded_hook("rsi_closeout", exc, ops_dir=target_ops)
        else:
            result["rsi_amortized_skip"] = True
            try:
                _atomic_write_json_local(
                    rsi_stamp_path,
                    {
                        "last_run_epoch": rsi_last,
                        "last_run_utc": str(rsi_stamp.get("last_run_utc") or ""),
                        "retires_since_run": rsi_pending,
                    },
                )
            except Exception:
                pass

    budget_ledger = None
    if target_ops.exists():
        try:
            budget_ledger = ob.get_budget_ledger(target_ops)
        except Exception as exc:
            budget_ledger = None
            _log_degraded_hook("budget_ledger_init", exc, ops_dir=target_ops)
    settled_ids: list[str] = []
    seen_res_ids: set[str] = set()
    shift_records: list[dict[str, Any]] = []
    cards_by_cid: dict[str, dict[str, Any]] = {}
    prior_costs: dict[str, float] = {}
    if cids and (actual_usd_arg is None or len(cids) > 1):
        try:
            from fractalpus.routing.thompson_bandit import measured_cost, tier_outcome_rows

            history, _ = tier_outcome_rows(target_ops)
            for row in history:
                if row.get("outcome_verified") is True and row.get("retirement_only") is not True:
                    cost = measured_cost(row)
                    if cost is not None:
                        prior_costs[str(row.get("conversation_id") or "").strip()] = cost
        except (OSError, UnicodeError) as exc:
            _log_degraded_hook("retire_cost_history", exc, ops_dir=target_ops)
    try:
        preloaded_card = ctx.get("retired_card") if isinstance(ctx.get("retired_card"), dict) else None
        for cid in cids:
            if len(cids) == 1 and preloaded_card:
                card = preloaded_card
            else:
                card = _read_shift_card_active_or_legacy(shifts_dir_hint or (target_ops / "shifts"), cid)
                if not card:
                    card = ob._resolve_retire_card_metadata(cid, shifts_dir=shifts_dir_hint, repo_root=repo_root)
            cards_by_cid[cid] = card if isinstance(card, dict) else {}
            res_id = str(card.get("budget_reservation_id") or "").strip()
            if not res_id and len(cids) == 1 and explicit_res_id:
                res_id = explicit_res_id
            if budget_ledger is not None and res_id and res_id not in seen_res_ids:
                seen_res_ids.add(res_id)
                if _finalize_budget_reservation_on_retire(
                    ob,
                    budget_ledger,
                    res_id,
                    passed_flag=passed_flag,
                    actual_usd=actual_usd_arg,
                    rollback_flag=rollback_flag,
                    target_ops=target_ops,
                ):
                    settled_ids.append(res_id)
            role_val = str(card.get("composable_role") or card.get("role") or ctx.get("role") or "coordinator").strip()
            level_val = str(card.get("level") or ctx.get("level") or "L2").strip()
            model_val = str(card.get("model") or card.get("effective_model_arg") or ctx.get("model") or "").strip()
            gear_val = _resolve_active_gear(cid, card, ctx, target_ops)
            resolved_wave_id = _resolve_retire_wave_id(wave_id, ctx, card, repo_root)
            evidence = _extract_verified_outcome_evidence(
                card,
                ctx,
                rollback_flag,
                conversation_id=cid,
                slot=str(slot or card.get("slot") or ""),
            )
            usd_val = (
                float(actual_usd_arg) if actual_usd_arg is not None and len(cids) == 1
                else prior_costs.get(cid, 0.0)
            )
            latency_s = _extract_latency_s(card, ctx)
            wall_s = float(latency_s) if latency_s is not None else 0.0
            owned_globs_val = card.get("owned_globs") or ctx.get("owned_globs")
            try:
                from fractalpus.routing.thompson_bandit import infer_repo_stack, normalize_complexity_bucket

                repo_stack_val = str(
                    card.get("repo_stack")
                    or ctx.get("repo_stack")
                    or infer_repo_stack(owned_globs=owned_globs_val, cwd=repo_root)
                )
                complexity_bucket_val = normalize_complexity_bucket(
                    card.get("complexity_bucket")
                    or ctx.get("complexity_bucket")
                    or card.get("risk_tier")
                    or ctx.get("risk_tier")
                    or gear_val
                )
            except Exception:
                repo_stack_val = str(card.get("repo_stack") or ctx.get("repo_stack") or "unknown")
                complexity_bucket_val = str(
                    card.get("complexity_bucket") or ctx.get("complexity_bucket") or gear_val or "unknown"
                )
            toe = ob._emit_retire_tier_outcome(
                ops_dir=target_ops,
                conversation_id=cid,
                budget_reservation_id=res_id,
                receipt_id=str(card.get("routing_receipt_id") or ""),
                model=model_val,
                level=level_val,
                role=role_val,
                active_gear=gear_val,
                passed=evidence["verified_pass"],
                actual_usd=usd_val,
                wall_seconds=wall_s,
                first_pass_ci=evidence["first_pass_ci"],
                merged=evidence["merged"],
                rolled_back=evidence["rolled_back"],
                pr_number=evidence["pr_number"],
                commit_sha=evidence["candidate_sha"],
                candidate_sha=evidence["candidate_sha"],
                verifier_verdict=evidence["verifier_verdict"],
                independent_verifier_passed=evidence["independent_verifier_passed"],
                outcome_verified=evidence["outcome_verified"],
                retirement_only=evidence["retirement_only"],
                wave_id=resolved_wave_id,
                reward_scalar=evidence["reward_scalar"],
                verified_non_pr_outcome=evidence["verified_non_pr_outcome"],
                complexity_bucket=complexity_bucket_val,
                repo_stack=repo_stack_val,
            )
            tier_written = isinstance(toe, dict)
            if tier_written:
                result["tier_outcomes_emitted"] += 1
            _card_sq_ov = card.get("squad_overlay") if isinstance(card.get("squad_overlay"), dict) else {}
            _ctx_sq_ov = ctx.get("squad_overlay") if isinstance(ctx.get("squad_overlay"), dict) else {}
            _merged_sq_ov = {**_ctx_sq_ov, **_card_sq_ov}
            _card_pre_bind = card.get("pre_dispatch_binding") if isinstance(card.get("pre_dispatch_binding"), dict) else {}
            _ctx_pre_bind = ctx.get("pre_dispatch_binding") if isinstance(ctx.get("pre_dispatch_binding"), dict) else {}
            _merged_pre_bind = {**_ctx_pre_bind, **_card_pre_bind}
            _done_data = (
                evidence.get("done_sentinel_data")
                if isinstance(evidence.get("done_sentinel_data"), dict)
                else None
            )
            attribution = _resolve_role_outcome_attribution(
                card=card,
                pre_dispatch_binding=_merged_pre_bind,
                squad_overlay=_merged_sq_ov,
                ctx=ctx,
                done_data=_done_data,
                owned_globs=owned_globs_val,
                role_val=role_val,
                level_val=level_val,
                slot=str(slot or card.get("slot") or ""),
                resolved_wave_id=resolved_wave_id,
            )
            eff_task_family = attribution["semantic_task_family"]
            eff_overlay_ids = list(attribution["overlay_ids"])
            eff_squad_id = attribution["squad_id"]
            utilized_behavior_verified = not _has_utilization_veto(
                ctx, evidence, _done_data, card, _merged_pre_bind, _merged_sq_ov
            )
            attribution_rejected = False
            if evidence["outcome_verified"] and target_ops.exists():
                try:
                    from fractalpus.bus_cells.routing_telemetry_cell import _replace_role_outcome
                    from fractalpus.specialization.models import RoleOutcomeEventV1
                    from fractalpus.specialization.store import (
                        SpecializationStore,
                        validate_attributed_role_outcome,
                    )

                    spec_store = SpecializationStore(
                        target_ops / "specialization",
                        resolve_worktree=False,
                        auto_evolve=False,
                        repo_root=repo_root,
                    )
                    outcome_event = RoleOutcomeEventV1(
                        event_id=f"retire:{cid}:{resolved_wave_id}",
                        outcome_link_id=str(card.get("outcome_link_id") or ""),
                        receipt_id=str(card.get("selection_receipt_id") or ""),
                        conversation_id=cid,
                        role_id=role_val,
                        overlay_ids=attribution["overlay_ids"],
                        prompt_sha256=str(card.get("prompt_sha256") or ""),
                        task_family=eff_task_family,
                        verified_pass=bool(evidence["verified_pass"]) and not evidence["rolled_back"],
                        first_pass_merge=bool(evidence["first_pass_merge"]) and not evidence["rolled_back"],
                        ci_passed=bool(evidence["ci_passed"]),
                        independent_verifier_passed=bool(evidence["independent_verifier_passed"]),
                        token_cost_usd=usd_val,
                        latency_sec=wall_s,
                        utilized_behavior_verified=utilized_behavior_verified,
                        recorded_utc=_utc_now_iso(),
                        persona_pair_id=attribution["persona_pair_id"],
                        position_slot=attribution["position_slot"],
                        overlay_id=attribution["overlay_id"],
                        squad_id=eff_squad_id,
                        semantic_task_family=eff_task_family,
                    )
                    validate_attributed_role_outcome(outcome_event)
                    _replace_role_outcome(
                        spec_store,
                        outcome_event,
                        {
                            "outcome_verified": True,
                            "pr_number": evidence["pr_number"],
                            "candidate_sha": str(evidence["candidate_sha"] or "").strip(),
                            "wave_id": str(resolved_wave_id or ""),
                            "verifier_verdict": str(evidence["verifier_verdict"] or "").strip().upper(),
                            "rolled_back": bool(evidence["rolled_back"]),
                            "verified_non_pr_outcome": evidence["verified_non_pr_outcome"] is True,
                            "active_gear": str(gear_val or "").strip().lower(),
                        },
                    )
                    result["role_outcomes_emitted"] += 1
                except ValueError as exc:
                    attribution_rejected = True
                    _log_degraded_hook("role_outcome_laundering_rejected", exc, ops_dir=target_ops)
                    result.setdefault("role_outcome_rejections", []).append(
                        f"{type(exc).__name__}: {exc}"
                    )
                except Exception as exc:
                    _log_degraded_hook("specialization_store", exc, ops_dir=target_ops)
            five_state = _classify_five_state_outcome(evidence, rolled_back=rollback_flag)
            eff_hat_ids = [
                str(x).strip()
                for x in (card.get("hat_ids") or ctx.get("hat_ids") or ())
                if str(x).strip()
            ]
            eff_specialist_id = str(card.get("specialist_id") or ctx.get("specialist_id") or "").strip() or (
                f"{role_val}:{'+'.join(eff_overlay_ids)}" if eff_overlay_ids else role_val
            )
            bai_mem_res = _record_active_bai_and_specialist_memory_on_retire(
                target_ops=target_ops,
                cid=cid,
                role_val=role_val,
                gear_val=gear_val,
                task_family=eff_task_family,
                overlay_ids=eff_overlay_ids,
                squad_id=eff_squad_id,
                hat_ids=eff_hat_ids,
                specialist_id=eff_specialist_id,
                evidence=evidence,
                five_state=five_state,
                persona_pair_id=attribution["persona_pair_id"],
                position_slot=attribution["position_slot"],
                is_placebo=bool(attribution.get("is_placebo", False)),
                utilized_behavior_verified=utilized_behavior_verified,
                attribution_rejected=attribution_rejected,
                observation_id=f"retire:{cid}:{resolved_wave_id}",
            )
            result.setdefault("bai_racer_updates", []).append(bai_mem_res)
            hooks_res = _emit_retire_ss31_reopen_witness_hooks(
                target_ops=target_ops,
                repo_root=repo_root,
                cid=cid,
                five_state=five_state,
                task_family=eff_task_family,
                card=card,
                ctx=ctx,
                evidence=evidence,
            )
            result.setdefault("outcome_hooks", []).append(hooks_res)
            crit_env = _emit_critical_resynthesis_envelope_if_needed(
                target_ops=target_ops,
                cid=cid,
                level_val=level_val,
                card=card,
                ctx=ctx,
                done_data=_done_data,
            )
            if crit_env is not None:
                result.setdefault("critical_resynthesis_envelopes", []).append(crit_env)
            shift_records.append(
                {
                    "conversation_id": cid,
                    "budget_reservation_id": res_id,
                    "level": level_val,
                    "role": role_val,
                    "model": model_val,
                    "active_gear": gear_val,
                    "passed": evidence["verified_pass"],
                    "outcome_state_5": five_state,
                    "task_family": eff_task_family,
                    "overlay_ids": eff_overlay_ids,
                    "squad_id": eff_squad_id,
                    "hat_ids": eff_hat_ids,
                    "specialist_id": eff_specialist_id,
                    "tier_written": tier_written,
                    "pr_number": evidence["pr_number"],
                    "candidate_sha": evidence["candidate_sha"],
                    "verified_non_pr_outcome": evidence["verified_non_pr_outcome"],
                    "verifier_verdict": evidence["verifier_verdict"],
                    "rolled_back": evidence["rolled_back"],
                    "outcome_verified": evidence["outcome_verified"],
                    "reward_scalar": evidence["reward_scalar"],
                    "operational_credit": evidence["operational_credit"],
                    "decision_effect_state": evidence["decision_effect_state"],
                    "decision_effect_enforced": evidence["decision_effect_enforced"],
                    "ci_passed": evidence["ci_passed"],
                    "first_pass_ci": evidence["first_pass_ci"],
                    "ci_evaluated": evidence.get("ci_evaluated", False),
                    "merged": evidence["merged"],
                    "independent_verifier_passed": evidence["independent_verifier_passed"],
                    "verifier_evaluated": evidence.get("verifier_evaluated", False),
                    "predicted_prob": evidence.get("predicted_prob"),
                    "wave_id": resolved_wave_id,
                    "actual_usd": usd_val,
                    "latency_s": latency_s,
                    "owned_globs": card.get("owned_globs") or ctx.get("owned_globs"),
                    "complexity_bucket": complexity_bucket_val,
                    "repo_stack": repo_stack_val,
                    "risk_tier": card.get("risk_tier") or ctx.get("risk_tier"),
                }
            )
            if target_ops.exists():
                try:
                    if _emit_cage_cal_telemetry_on_retire(
                        target_ops=target_ops,
                        cid=cid,
                        card=card,
                        ctx=ctx,
                        passed_flag=evidence["verified_pass"] if evidence["outcome_verified"] else passed_flag,
                    ):
                        result["cage_cal_entries"] += 1
                except Exception as exc:
                    _log_degraded_hook("cage_cal", exc, ops_dir=target_ops)
        if budget_ledger is not None:
            if explicit_res_id and explicit_res_id not in seen_res_ids and not cids:
                if _finalize_budget_reservation_on_retire(
                    ob,
                    budget_ledger,
                    explicit_res_id,
                    passed_flag=passed_flag,
                    actual_usd=actual_usd_arg,
                    rollback_flag=rollback_flag,
                    target_ops=target_ops,
                ):
                    settled_ids.append(explicit_res_id)
            try:
                budget_ledger.reap_expired()
            except Exception as exc:
                _log_degraded_hook("budget_reap_expired", exc, ops_dir=target_ops)
    finally:
        if budget_ledger is not None:
            try:
                budget_ledger.close()
            except Exception:
                pass

    if target_ops.exists() and shift_records:
        try:
            blame_report = _attribute_and_record_causal_blame_on_retire(
                target_ops=target_ops,
                shift_records=shift_records,
            )
            result["causal_blame"] = blame_report
            result["causal_blame_records_emitted"] = blame_report["blame_records_emitted"]
            result["brier_outcomes_emitted"] = blame_report["brier_outcomes_emitted"]
        except Exception as exc:
            _log_degraded_hook("causal_blame", exc, ops_dir=target_ops)
        if any(r.get("outcome_verified") for r in shift_records):
            try:
                result["thompson_updates"] = _update_thompson_bandit_on_retire(
                    target_ops=target_ops,
                    repo_root=repo_root,
                    shift_records=shift_records,
                )
            except Exception as exc:
                _log_degraded_hook("thompson_bandit", exc, ops_dir=target_ops)
            try:
                result["pareto_bandit_updates"] = _update_pareto_bandit_on_retire(
                    target_ops=target_ops,
                    shift_records=shift_records,
                )
            except Exception as exc:
                _log_degraded_hook("pareto_bandit", exc, ops_dir=target_ops)
        auto_evolve_ran, speciation_ran = _run_amortized_speciation_and_evolve(
            repo_root=repo_root,
            target_ops=target_ops,
            retired_count=len(shift_records),
            ctx=ctx,
        )
        result["auto_evolve_ran"] = auto_evolve_ran
        result["speciation_ran"] = speciation_ran

    if target_ops.exists() and cids:
        try:
            custody_res = _transfer_integration_backlog_custody_on_retire(
                target_ops=target_ops,
                retired_cids=cids,
                cards_by_cid=cards_by_cid,
                ctx=ctx,
            )
            result["backlog_custody_transfer"] = custody_res
            result["backlog_transferred_count"] = int(custody_res.get("transferred_count") or 0)
        except Exception as exc:
            result["ok"] = False
            result["backlog_custody_transfer"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            _log_degraded_hook("integration_backlog_custody", exc, ops_dir=target_ops)

    if not dry_run and not bool(ctx.get("skip_worktree_cleanup", False)) and cids:
        try:
            cleanup_report = _cleanup_retired_worktree_pool(
                repo_root=repo_root,
                retired_cids=cids,
                ops_dir=target_ops,
                dry_run=dry_run,
            )
            if cleanup_report is not None:
                result["worktree_pool_cleanup"] = cleanup_report
        except Exception as exc:
            result["worktree_pool_cleanup"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            _log_degraded_hook("worktree_pool_cleanup", exc, ops_dir=target_ops)

    if not dry_run and cids:
        try:
            pruned_count = _prune_retired_card_hints(cids)
            if pruned_count is not None:
                result["card_hints_pruned"] = pruned_count
        except Exception as exc:
            _log_degraded_hook("card_hints_prune", exc, ops_dir=target_ops)

    result["budget_settled"] = settled_ids
    return result


def cmd_rotate(args: argparse.Namespace) -> int:
    ob = resolve_org_bus()
    try:
        result = ob.org_bus_supervisor.rotate_conversation(
            args.from_cid,
            args.handoff_dir,
            args.trigger,
            new_cid=str(getattr(args, "new_cid", "") or "").strip(),
            exclude_cids=list(getattr(args, "exclude_cid", None) or []),
            archive=bool(getattr(args, "archive", True)),
            recursive=bool(getattr(args, "recursive", True)),
            prefix=str(getattr(args, "prefix", "[SHIFT-ENDED]") or "[SHIFT-ENDED]"),
            shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
            repo_root=str(getattr(args, "repo_root", "") or ""),
            manifest_path=str(getattr(args, "manifest", "") or ""),
            registry_json=str(getattr(args, "registry_json", "") or ""),
            dry_run=bool(getattr(args, "dry_run", False)),
            call_cs_fn=ob.call_cs,
            resolve_shifts_dir_fn=ob._resolve_shifts_dir_for_manifest,
            atomic_write_json_fn=ob._atomic_write_json,
        )
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr, flush=True)
        return 2
    if (
        result.get("ok", False)
        and not bool(getattr(args, "dry_run", False))
        and bool(getattr(args, "archive", True))
        and not _should_skip_auto_reap(args)
    ):
        try:
            ob._best_effort_reap_orphans(
                shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
                repo_root=str(getattr(args, "repo_root", "") or ""),
                dry_run=False,
            )
        except Exception as exc:
            _log_degraded_hook("auto_reap_orphans", exc)
    print(json.dumps(result, indent=2), flush=True)
    return 0 if result.get("ok", False) else 1


def parse_batch_cids(raw_values: Sequence[str] | None) -> list[str]:
    """Normalize space/comma-separated CID tokens into a deduplicated ordered list."""
    if not raw_values:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in raw_values:
        if raw is None:
            continue
        for piece in str(raw).split(","):
            cid = piece.strip()
            if cid and cid not in seen:
                seen.add(cid)
                out.append(cid)
    return out


def resolve_retire_targets(args: argparse.Namespace) -> dict[str, Any]:
    """Validate and resolve target selectors for ``cmd_retire``.

    Returns either an error dict ``{"ok": False, "error": ..., "conflicting_flags": [...]}``
    or a resolved mode dict with ``"ok": True`` and ``"mode"`` in
    ``{"single", "batch", "slot", "all_completed", "manifest"}``.
    """
    cid_arg = str(getattr(args, "conversation_id", "") or "").strip()
    raw_cids_flag = getattr(args, "cids", None)
    raw_positional = getattr(args, "positional_cids", None)
    manifest_arg = str(getattr(args, "manifest", "") or "").strip()
    slot_arg = str(getattr(args, "slot", "") or "").strip()
    all_completed_flag = bool(getattr(args, "all_completed", False))

    cids_flag_provided = raw_cids_flag is not None and len(raw_cids_flag) > 0
    positional_provided = raw_positional is not None and len(raw_positional) > 0

    active_selectors = [
        name
        for name, present in (
            ("--conversation-id/--cid", bool(cid_arg)),
            ("--cids", cids_flag_provided),
            ("positional conversation_id", positional_provided),
            ("--slot", bool(slot_arg)),
            ("--all-completed", all_completed_flag),
        )
        if present
    ]
    if len(active_selectors) > 1:
        return {
            "ok": False,
            "error": (
                f"Conflicting target selectors: {', '.join(active_selectors)} "
                "cannot be combined."
            ),
            "conflicting_flags": active_selectors,
        }

    if cids_flag_provided:
        parsed_cids = parse_batch_cids(raw_cids_flag)
        if not parsed_cids:
            return {
                "ok": False,
                "error": "--cids provided no valid conversation IDs.",
            }
        return {
            "ok": True,
            "mode": "batch",
            "source": "cids_flag",
            "cids": parsed_cids,
        }

    if positional_provided:
        parsed_pos = parse_batch_cids(raw_positional)
        if not parsed_pos:
            return {
                "ok": False,
                "error": "Positional conversation_id provided no valid conversation IDs.",
            }
        is_multi = (
            len(parsed_pos) > 1
            or len(raw_positional) > 1
            or any("," in str(tok) for tok in raw_positional)
        )
        if is_multi:
            return {
                "ok": True,
                "mode": "batch",
                "source": "positional",
                "cids": parsed_pos,
            }
        return {
            "ok": True,
            "mode": "single",
            "source": "positional",
            "conversation_id": parsed_pos[0],
        }

    if cid_arg:
        return {
            "ok": True,
            "mode": "single",
            "source": "conversation_id_flag",
            "conversation_id": cid_arg,
        }

    if all_completed_flag:
        return {"ok": True, "mode": "all_completed"}

    if slot_arg:
        return {"ok": True, "mode": "slot", "slot": slot_arg}

    if manifest_arg:
        return {"ok": True, "mode": "manifest", "manifest": manifest_arg}

    return {
        "ok": False,
        "error": (
            "Provide --conversation-id/--cid, --cids, positional conversation_id(s), "
            "--slot, --manifest, or --all-completed."
        ),
    }


def _is_root_retired(target_cid: str, res: Any) -> tuple[bool, str]:
    """Verify that ``retire_conversation_tree`` confirmed retiring ``target_cid``."""
    del target_cid
    if not isinstance(res, dict):
        return False, "invalid_retire_response"
    if res.get("ok") is False:
        return False, str(res.get("error") or "retire_failed")
    if str(res.get("status") or "").strip().lower() == "draining":
        return False, "root_draining"
    if "retired" in res and not str(res.get("retired") or "").strip():
        if res.get("skipped_shift_successors"):
            return False, "root_excluded_or_skipped"
        return False, "root_not_retired"
    return True, ""


def _order_batch_cids_bottom_up(
    batch_cids: Sequence[str],
    cards_map: dict[str, Any] | None,
) -> list[str]:
    """Order ``batch_cids`` so descendants precede ancestors (safe on cycles/missing links)."""
    ordered_input = list(batch_cids)
    if len(ordered_input) <= 1 or not isinstance(cards_map, dict) or not cards_map:
        return ordered_input
    index_by_cid = {cid: idx for idx, cid in enumerate(ordered_input)}
    batch_set = set(index_by_cid)
    parent_by_cid: dict[str, str] = {}
    for cid, card in cards_map.items():
        if not isinstance(card, dict):
            continue
        c_key = str(cid or "").strip()
        if not c_key:
            continue
        p_val = str(
            card.get("parent_conversation_id")
            or card.get("parent_cid")
            or card.get("parent")
            or ""
        ).strip()
        if p_val and p_val != c_key:
            parent_by_cid[c_key] = p_val

    children_in_batch: dict[str, list[str]] = {cid: [] for cid in ordered_input}
    for cid in ordered_input:
        cur = parent_by_cid.get(cid)
        seen: set[str] = {cid}
        while cur and cur not in seen:
            seen.add(cur)
            if cur in batch_set:
                children_in_batch[cur].append(cid)
                break
            cur = parent_by_cid.get(cur)

    result: list[str] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def _visit(cid: str) -> None:
        if cid in visited or cid in visiting:
            return
        visiting.add(cid)
        for child in sorted(children_in_batch.get(cid, ()), key=lambda c: index_by_cid[c]):
            _visit(child)
        visiting.discard(cid)
        visited.add(cid)
        result.append(cid)

    for cid in ordered_input:
        _visit(cid)
    return result


def _extract_confirmed_retired_cids(requested_cid: str, res: Any) -> list[str]:
    """Extract only confirmed-retired root and descendant CIDs from a retire tree result."""
    confirmed: list[str] = []
    root_ok, _ = _is_root_retired(requested_cid, res)
    if root_ok:
        r_cid = str((res.get("retired") if isinstance(res, dict) else None) or requested_cid).strip()
        if r_cid and r_cid not in confirmed:
            confirmed.append(r_cid)
    if isinstance(res, dict):
        for key in ("retired_descendants", "descendants"):
            raw = res.get(key)
            if not isinstance(raw, list):
                continue
            for item in raw:
                if isinstance(item, str) and item.strip():
                    c = item.strip()
                    if c not in confirmed:
                        confirmed.append(c)
                elif isinstance(item, dict) and item.get("ok") is not False and not item.get("skipped"):
                    c = str(item.get("conversation_id") or item.get("retired") or item.get("cid") or "").strip()
                    if c and c not in confirmed:
                        confirmed.append(c)
    return confirmed


def execute_batch_retire(
    batch_cids: Sequence[str],
    *,
    retire_one_fn: Callable[[str], dict[str, Any]],
    parallel_retire_fn: Callable[..., list[Any]] | None = None,
    post_retire_fn: Callable[[list[str]], dict[str, Any]] | None = None,
    reap_orphans_fn: Callable[[], None] | None = None,
    archive: bool = True,
    recursive: bool = True,
    dry_run: bool = False,
    skip_auto_reap: bool = False,
    skip_worktree_cleanup: bool = False,
) -> tuple[dict[str, Any], int]:
    """Execute batch retirement over ``batch_cids`` with honest partial-failure reporting."""
    requested = list(batch_cids)

    if dry_run:
        planned = [
            {
                "conversation_id": cid,
                "dry_run": True,
                "planned_archive": archive,
                "planned_recursive": recursive,
            }
            for cid in requested
        ]
        post_retire = (
            post_retire_fn([])
            if callable(post_retire_fn)
            else {"ok": True, "skipped": "dry_run"}
        )
        payload: dict[str, Any] = {
            "batch": True,
            "dry_run": True,
            "requested_cids": requested,
            "planned": planned,
            "retired": [],
            "errors": [],
            "retired_count": 0,
            "error_count": 0,
            "summary": {
                "requested": len(requested),
                "planned": len(planned),
                "retired": 0,
                "failed": 0,
                "all_succeeded": True,
                "dry_run": True,
                "archive": archive,
                "recursive": recursive,
                "reap_orphans": bool(archive and not skip_auto_reap),
                "worktree_cleanup": not skip_worktree_cleanup,
            },
            "post_retire": post_retire,
        }
        return payload, 0

    retired_entries: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    retired_cids: list[str] = []

    def _record_result(l_cid: str, res: Any) -> None:
        confirmed, reason = _is_root_retired(l_cid, res)
        if not confirmed:
            err_entry: dict[str, Any] = {
                "conversation_id": l_cid,
                "error": reason,
            }
            if isinstance(res, dict):
                if res.get("skipped_shift_successors"):
                    err_entry["skipped_shift_successors"] = res["skipped_shift_successors"]
                if res.get("status"):
                    err_entry["status"] = res["status"]
            errors.append(err_entry)
            return
        retired_entries.append(
            {"conversation_id": l_cid, "ok": True, "result": res}
        )
        retired_cids.append(l_cid)
        if isinstance(res, dict) and res.get("descendant_errors"):
            errors.append(
                {
                    "conversation_id": l_cid,
                    "error": "descendant_retire_errors",
                    "descendant_errors": res["descendant_errors"],
                }
            )

    if parallel_retire_fn is not None and len(requested) > 1 and not recursive:
        lock = threading.Lock()
        in_flight: dict[str, threading.Event] = {}
        worker_outcomes: dict[str, tuple[bool, Any]] = {}

        def _guarded_retire_one(l_cid: str) -> dict[str, Any]:
            with lock:
                if l_cid in in_flight:
                    raise RuntimeError(f"retire_already_in_flight: {l_cid}")
                ev = threading.Event()
                in_flight[l_cid] = ev
            try:
                val = retire_one_fn(l_cid)
            except Exception as exc:
                with lock:
                    worker_outcomes[l_cid] = (False, f"{type(exc).__name__}: {exc}")
                raise
            else:
                with lock:
                    worker_outcomes[l_cid] = (True, val)
                return val
            finally:
                ev.set()

        rpc_results = parallel_retire_fn(
            requested,
            _guarded_retire_one,
            max_workers=max(1, min(len(requested), max(1, (os.cpu_count() or 1) * 2))),
            timeout_s=30.0,
            retries=0,
            retry_backoff_s=0.0,
        )
        # Drain every in-flight mutation thread before running hooks or cleanup.
        with lock:
            pending_events = list(in_flight.values())
        for ev in pending_events:
            ev.wait()
        with lock:
            settled_outcomes = dict(worker_outcomes)

        seen_items: set[str] = set()
        for r in rpc_results:
            l_cid = str(getattr(r, "item", "") or "")
            seen_items.add(l_cid)
            if l_cid in settled_outcomes:
                ok_val, payload_val = settled_outcomes[l_cid]
                if ok_val:
                    _record_result(l_cid, payload_val)
                else:
                    errors.append({"conversation_id": l_cid, "error": str(payload_val)})
            elif getattr(r, "ok", False):
                _record_result(l_cid, getattr(r, "value", None))
            else:
                errors.append(
                    {
                        "conversation_id": l_cid,
                        "error": str(getattr(r, "error", None) or "retire_failed"),
                    }
                )
        for l_cid in requested:
            if l_cid not in seen_items:
                if l_cid in settled_outcomes:
                    ok_val, payload_val = settled_outcomes[l_cid]
                    if ok_val:
                        _record_result(l_cid, payload_val)
                    else:
                        errors.append({"conversation_id": l_cid, "error": str(payload_val)})
                else:
                    errors.append({"conversation_id": l_cid, "error": "retire_missing_result"})
    else:
        for l_cid in requested:
            try:
                res = retire_one_fn(l_cid)
                _record_result(l_cid, res)
            except Exception as exc:
                errors.append(
                    {
                        "conversation_id": l_cid,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )

    if retired_cids:
        post_retire = (
            post_retire_fn(retired_cids)
            if callable(post_retire_fn)
            else {"ok": True, "retired_count": len(retired_cids)}
        )
        if archive and not skip_auto_reap and callable(reap_orphans_fn):
            reap_orphans_fn()
    else:
        post_retire = {"ok": True, "skipped": "no_retirements", "retired_count": 0}

    payload = {
        "batch": True,
        "dry_run": False,
        "requested_cids": requested,
        "retired": retired_entries,
        "errors": errors,
        "retired_count": len(retired_cids),
        "error_count": len(errors),
        "summary": {
            "requested": len(requested),
            "retired": len(retired_cids),
            "failed": len(errors),
            "all_succeeded": len(errors) == 0,
            "archive": archive,
            "recursive": recursive,
            "reap_orphans": bool(archive and not skip_auto_reap and retired_cids),
            "worktree_cleanup": bool(not skip_worktree_cleanup and retired_cids),
        },
        "post_retire": post_retire,
    }
    return payload, (1 if errors else 0)


def cmd_retire(args: argparse.Namespace) -> int:
    ob = resolve_org_bus()
    target = resolve_retire_targets(args)
    if not target.get("ok"):
        err_payload: dict[str, Any] = {"error": target["error"]}
        if target.get("conflicting_flags"):
            err_payload["conflicting_flags"] = target["conflicting_flags"]
        print(json.dumps(err_payload), file=sys.stderr, flush=True)
        return 2

    mode = target["mode"]
    cid_arg = str(target.get("conversation_id") or "").strip() if mode == "single" else ""
    batch_cids: list[str] = list(target.get("cids") or []) if mode == "batch" else []
    manifest_arg = str(getattr(args, "manifest", "") or "").strip()
    slot_arg = str(getattr(args, "slot", "") or "").strip()
    all_completed_flag = mode == "all_completed"
    if cid_arg:
        ob._warn_non_uuid_cid(cid_arg, context="cmd_retire")
    for b_cid in batch_cids:
        ob._warn_non_uuid_cid(b_cid, context="cmd_retire")

    shifts_dir_arg = str(getattr(args, "shifts_dir", "") or "")
    repo_root_arg = str(getattr(args, "repo_root", "") or "")
    archive_flag = bool(getattr(args, "archive", True))
    raw_recursive = getattr(args, "recursive", None)
    recursive_flag = True if raw_recursive is None else bool(raw_recursive)
    cascade_active_flag = bool(getattr(args, "cascade_active", False))
    exclude_cids_arg = [
        str(c).strip()
        for c in (getattr(args, "exclude_cid", None) or [])
        if str(c).strip()
    ]
    prefix_arg = args.prefix or "[SHIFT-ENDED]"
    dry_run_flag = bool(getattr(args, "dry_run", False))

    resolved_repo = pathlib.Path(repo_root_arg) if repo_root_arg else pathlib.Path.cwd()
    ops_dir_arg = str(getattr(args, "ops_dir", "") or "").strip() or None
    retire_ops_dir = (
        pathlib.Path(ops_dir_arg)
        if ops_dir_arg
        else (resolved_repo / ".ops")
    )
    wave_id_arg = str(getattr(args, "wave_id", "") or "").strip() or None
    resolved_shifts_dir = ob.pcp_engine.resolve_shifts_dir(
        ws_root=resolved_repo,
        explicit_shifts_dir=shifts_dir_arg or None,
    )

    def _call_retire_tree(
        target_cid: str,
        *,
        manifest_path_val: str = "",
        exclude_cids_override: list[str] | None = None,
    ) -> dict[str, Any]:
        eff_excludes = exclude_cids_arg if exclude_cids_override is None else exclude_cids_override
        try:
            return ob.retire_conversation_tree(
                target_cid,
                archive=archive_flag,
                recursive=recursive_flag,
                prefix=prefix_arg,
                shifts_dir=shifts_dir_arg,
                repo_root=repo_root_arg,
                manifest_path=manifest_path_val,
                cascade_active=cascade_active_flag,
                exclude_cids=eff_excludes,
            )
        except TypeError:
            return ob.retire_conversation_tree(
                target_cid,
                archive=archive_flag,
                recursive=recursive_flag,
                prefix=prefix_arg,
                shifts_dir=shifts_dir_arg,
                repo_root=repo_root_arg,
                manifest_path=manifest_path_val,
            )

    def _retire_one_cid(target_cid: str) -> dict[str, Any]:
        return _call_retire_tree(target_cid, manifest_path_val=manifest_arg)

    if mode == "batch":
        res_id_arg = str(getattr(args, "budget_reservation_id", "") or "").strip()
        if res_id_arg and len(batch_cids) > 1:
            print(
                json.dumps(
                    {
                        "error": (
                            "--budget-reservation-id cannot be combined with multiple "
                            "batch conversation IDs; retire individually or omit it."
                        ),
                        "conflicting_flags": ["--budget-reservation-id", "--cids"],
                    }
                ),
                file=sys.stderr,
                flush=True,
            )
            return 2

        ordered_batch_cids = list(batch_cids)
        if recursive_flag and len(ordered_batch_cids) > 1:
            try:
                cards_for_order = _merge_active_shift_cards_map(
                    resolved_shifts_dir,
                    ob._load_shift_cards_map(
                        resolved_shifts_dir,
                        repo_root=resolved_repo,
                    ),
                )
            except Exception:
                cards_for_order = _merge_active_shift_cards_map(resolved_shifts_dir)
            ordered_batch_cids = _order_batch_cids_bottom_up(
                ordered_batch_cids,
                cards_for_order,
            )

        def _retire_batch_cid(target_cid: str) -> dict[str, Any]:
            if recursive_flag and len(ordered_batch_cids) > 1:
                sibling_excludes = list(
                    dict.fromkeys(
                        [*exclude_cids_arg, *(c for c in ordered_batch_cids if c != target_cid)]
                    )
                )
                return _call_retire_tree(
                    target_cid,
                    manifest_path_val=manifest_arg,
                    exclude_cids_override=sibling_excludes,
                )
            return _retire_one_cid(target_cid)

        skip_reap = _should_skip_auto_reap(args)
        skip_wt_cleanup = bool(getattr(args, "no_worktree_cleanup", False))

        def _batch_post_retire(succeeded_cids: list[str]) -> dict[str, Any]:
            return _run_post_retire_hooks(
                repo_root=resolved_repo,
                ops_dir=retire_ops_dir,
                wave_id=wave_id_arg,
                retired_cids=succeeded_cids,
                dry_run=dry_run_flag,
                context={
                    "mode": "batch_cids",
                    "manifest": manifest_arg or None,
                    "shifts_dir": shifts_dir_arg,
                    "reservation_id": res_id_arg if len(ordered_batch_cids) == 1 else "",
                    "rollback_budget": bool(getattr(args, "rollback_budget", False)),
                    "actual_usd": getattr(args, "actual_usd", None),
                    "skip_worktree_cleanup": skip_wt_cleanup,
                },
            )

        def _batch_reap_orphans() -> None:
            try:
                ob._best_effort_reap_orphans(
                    shifts_dir=shifts_dir_arg,
                    repo_root=str(resolved_repo or ""),
                    dry_run=False,
                )
            except Exception as exc:
                _log_degraded_hook("auto_reap_orphans", exc, ops_dir=retire_ops_dir)

        payload, rc = execute_batch_retire(
            ordered_batch_cids,
            retire_one_fn=_retire_batch_cid,
            parallel_retire_fn=getattr(ob, "parallel_retire_tree", None),
            post_retire_fn=_batch_post_retire,
            reap_orphans_fn=_batch_reap_orphans,
            archive=archive_flag,
            recursive=recursive_flag,
            dry_run=dry_run_flag,
            skip_auto_reap=skip_reap,
            skip_worktree_cleanup=skip_wt_cleanup,
        )
        if not dry_run_flag and archive_flag:
            batch_archive_cids: list[str] = []
            for entry in payload.get("retired") or ():
                if not isinstance(entry, dict):
                    continue
                entry_cid = str(entry.get("conversation_id") or "").strip()
                for c in _extract_confirmed_retired_cids(entry_cid, entry.get("result")):
                    if c not in batch_archive_cids:
                        batch_archive_cids.append(c)
            if batch_archive_cids:
                archived_cards = _archive_retired_card_files(
                    resolved_shifts_dir,
                    batch_archive_cids,
                    ops_dir=retire_ops_dir,
                    cascade=False,
                )
                if isinstance(payload.get("post_retire"), dict) and archived_cards:
                    payload["post_retire"]["archived_cards"] = archived_cards
        print(json.dumps(payload), flush=True)
        return rc

    if all_completed_flag and not cid_arg:
        cards_map = _merge_active_shift_cards_map(
            resolved_shifts_dir,
            ob._load_shift_cards_map(resolved_shifts_dir, repo_root=resolved_repo),
        )
        manifest_cids: set[str] | None = None
        if manifest_arg:
            m_path = pathlib.Path(manifest_arg).resolve()
            try:
                raw_m = json.loads(m_path.read_text(encoding="utf-8-sig"))
                m_entries, _ = ob.org_bus_supervisor._normalize_registry_payload(raw_m)
            except Exception as exc:
                print(
                    json.dumps({"manifest": str(m_path), "error": f"Failed to load manifest: {exc}"}),
                    file=sys.stderr,
                    flush=True,
                )
                return 2
            # Strictly scope --all-completed ONLY to CIDs present in --manifest!
            manifest_cids = {
                str(e.get("conversation_id") or e.get("cid") or e.get("id") or "").strip().lower()
                for e in m_entries
                if isinstance(e, dict)
            }
            manifest_cids.discard("")
        selected: list[tuple[str, str]] = []
        seen_sel: set[str] = set()
        for card_cid, card in sorted(cards_map.items()):
            norm_card_cid = str(card_cid or "").strip().lower()
            if manifest_cids is not None and (not manifest_cids or norm_card_cid not in manifest_cids):
                continue
            if card.get("retired") or card.get("active") is False:
                continue
            if ob._is_card_completed(card, expected_cid=card_cid):
                seen_sel.add(card_cid)
                selected.append((str(card.get("slot") or "").strip(), card_cid))
        lanes: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        retired_cids: list[str] = []
        if dry_run_flag:
            for slot_name, lane_cid in selected:
                lanes.append(
                    {
                        "slot": slot_name,
                        "conversation_id": lane_cid,
                        "dry_run": True,
                        "planned_archive": archive_flag,
                        "planned_recursive": recursive_flag,
                    }
                )
        elif selected:
            sel_cids = [lane_cid for _, lane_cid in selected]
            slot_by_cid = {lane_cid: slot_name for slot_name, lane_cid in selected}
            if ob.parallel_retire_tree is not None and len(sel_cids) > 1:
                rpc_results = ob.parallel_retire_tree(
                    sel_cids,
                    _retire_one_cid,
                    max_workers=max(1, min(len(sel_cids), max(1, (os.cpu_count() or 1) * 2))),
                    timeout_s=30.0,
                    retries=1,
                    retry_backoff_s=0.5,
                )
                for r in rpc_results:
                    l_cid = r.item
                    l_slot = slot_by_cid.get(l_cid, "")
                    if r.ok and isinstance(r.value, dict):
                        lanes.append({"slot": l_slot, "conversation_id": l_cid, "result": r.value})
                        retired_cids.append(l_cid)
                        if r.value.get("descendant_errors"):
                            errors.append({"slot": l_slot, "conversation_id": l_cid, "descendant_errors": r.value["descendant_errors"]})
                    else:
                        errors.append({"slot": l_slot, "conversation_id": l_cid, "error": str(r.error or "retire_failed")})
            else:
                for slot_name, lane_cid in selected:
                    try:
                        res = _retire_one_cid(lane_cid)
                        lanes.append({"slot": slot_name, "conversation_id": lane_cid, "result": res})
                        retired_cids.append(lane_cid)
                        if res.get("descendant_errors"):
                            errors.append({"slot": slot_name, "conversation_id": lane_cid, "descendant_errors": res["descendant_errors"]})
                    except Exception as exc:
                        errors.append({"slot": slot_name, "conversation_id": lane_cid, "error": str(exc)})
        retired_count = len(retired_cids)
        post_retire = _run_post_retire_hooks(
            repo_root=resolved_repo,
            ops_dir=retire_ops_dir,
            wave_id=wave_id_arg,
            retired_cids=retired_cids,
            dry_run=dry_run_flag,
            context={
                "mode": "all_completed",
                "manifest": manifest_arg or None,
                "shifts_dir": shifts_dir_arg,
                "rollback_budget": bool(getattr(args, "rollback_budget", False)),
                "actual_usd": getattr(args, "actual_usd", None),
                "skip_worktree_cleanup": bool(getattr(args, "no_worktree_cleanup", False)),
            },
        )
        payload = {
            "all_completed": True,
            "manifest": str(pathlib.Path(manifest_arg).resolve()) if manifest_arg else None,
            "dry_run": dry_run_flag,
            "selected_count": len(selected),
            "retired_count": retired_count,
            "lanes": lanes,
            "errors": errors,
            "post_retire": post_retire,
        }
        if not dry_run_flag and archive_flag and lanes:
            ac_archive_cids: list[str] = []
            for lane in lanes:
                if not isinstance(lane, dict):
                    continue
                lane_cid = str(lane.get("conversation_id") or "").strip()
                for c in _extract_confirmed_retired_cids(lane_cid, lane.get("result")):
                    if c not in ac_archive_cids:
                        ac_archive_cids.append(c)
            if ac_archive_cids:
                archived_cards = _archive_retired_card_files(
                    resolved_shifts_dir,
                    ac_archive_cids,
                    ops_dir=retire_ops_dir,
                    cascade=False,
                )
                if isinstance(post_retire, dict) and archived_cards:
                    post_retire["archived_cards"] = archived_cards
        if not dry_run_flag and archive_flag and not _should_skip_auto_reap(args):
            try:
                ob._best_effort_reap_orphans(
                    shifts_dir=shifts_dir_arg,
                    repo_root=str(resolved_repo or ""),
                    dry_run=False,
                )
            except Exception as exc:
                _log_degraded_hook("auto_reap_orphans", exc, ops_dir=retire_ops_dir)
        print(json.dumps(payload), flush=True)
        return 1 if errors else 0

    if slot_arg and not cid_arg:
        cards_map = _merge_active_shift_cards_map(
            resolved_shifts_dir,
            ob._load_shift_cards_map(resolved_shifts_dir, repo_root=resolved_repo),
        )
        matching_cids: list[str] = []
        seen_cids: set[str] = set()
        for card_cid, card in cards_map.items():
            if str(card.get("slot") or "").strip() != slot_arg:
                continue
            if ob._is_retired_card(card):
                continue
            if card_cid not in seen_cids:
                seen_cids.add(card_cid)
                matching_cids.append(card_cid)
        if manifest_arg:
            manifest_path = pathlib.Path(manifest_arg).resolve()
            try:
                raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
                entries, _ = ob.org_bus_supervisor._normalize_registry_payload(raw_manifest)
            except Exception as exc:
                print(
                    json.dumps({"manifest": str(manifest_path), "error": f"Failed to load manifest: {exc}"}),
                    file=sys.stderr,
                    flush=True,
                )
                return 2
            for entry in entries:
                if str(entry.get("slot") or "").strip() == slot_arg:
                    if ob._is_retired_card(entry):
                        continue
                    e_cid = str(entry.get("conversation_id") or entry.get("cid") or entry.get("id") or "").strip()
                    if e_cid and e_cid not in seen_cids:
                        seen_cids.add(e_cid)
                        matching_cids.append(e_cid)
        if not matching_cids:
            print(
                json.dumps({"error": f"No unretired shift card found for --slot '{slot_arg}'."}),
                file=sys.stderr,
                flush=True,
            )
            return 2
        if len(matching_cids) > 1:
            print(
                json.dumps({
                    "error": f"Multiple unretired conversation IDs found for --slot '{slot_arg}'. Use --cid to disambiguate.",
                    "matching_cids": sorted(matching_cids),
                }),
                file=sys.stderr,
                flush=True,
            )
            return 2
        cid_arg = matching_cids[0]

    if manifest_arg and not cid_arg:
        manifest_path = pathlib.Path(manifest_arg).resolve()
        try:
            raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
            entries, _ = ob.org_bus_supervisor._normalize_registry_payload(raw_manifest)
        except Exception as exc:
            print(
                json.dumps({"manifest": str(manifest_path), "error": f"Failed to load manifest: {exc}"}),
                file=sys.stderr,
                flush=True,
            )
            return 2

        manifest_targets: list[tuple[str, str]] = []
        for entry in entries:
            lane_cid = str(entry.get("conversation_id") or entry.get("cid") or entry.get("id") or "").strip()
            slot = str(entry.get("slot") or "").strip()
            if not lane_cid:
                continue
            manifest_targets.append((slot, lane_cid))

        lanes: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        retired_cids: list[str] = []
        if dry_run_flag:
            for slot, lane_cid in manifest_targets:
                lanes.append(
                    {
                        "slot": slot,
                        "conversation_id": lane_cid,
                        "dry_run": True,
                        "planned_archive": archive_flag,
                        "planned_recursive": recursive_flag,
                    }
                )
        elif manifest_targets:
            m_cids = [lc for _, lc in manifest_targets]
            m_slot_by_cid = {lc: sl for sl, lc in manifest_targets}

            def _retire_manifest_cid(target_cid: str) -> dict[str, Any]:
                return _call_retire_tree(target_cid, manifest_path_val=str(manifest_path))

            if ob.parallel_retire_tree is not None and len(m_cids) > 1:
                rpc_results = ob.parallel_retire_tree(
                    m_cids,
                    _retire_manifest_cid,
                    max_workers=max(1, min(len(m_cids), max(1, (os.cpu_count() or 1) * 2))),
                    timeout_s=30.0,
                    retries=1,
                    retry_backoff_s=0.5,
                )
                for r in rpc_results:
                    l_cid = r.item
                    l_slot = m_slot_by_cid.get(l_cid, "")
                    if r.ok and isinstance(r.value, dict):
                        lanes.append({"slot": l_slot, "conversation_id": l_cid, "result": r.value})
                        retired_cids.append(l_cid)
                        if r.value.get("descendant_errors"):
                            errors.append({"slot": l_slot, "conversation_id": l_cid, "descendant_errors": r.value["descendant_errors"]})
                    else:
                        errors.append({"slot": l_slot, "conversation_id": l_cid, "error": str(r.error or "retire_failed")})
            else:
                for slot, lane_cid in manifest_targets:
                    try:
                        res = _retire_manifest_cid(lane_cid)
                        lanes.append({"slot": slot, "conversation_id": lane_cid, "result": res})
                        retired_cids.append(lane_cid)
                        if res.get("descendant_errors"):
                            errors.append({"slot": slot, "conversation_id": lane_cid, "descendant_errors": res["descendant_errors"]})
                    except Exception as exc:
                        errors.append({"slot": slot, "conversation_id": lane_cid, "error": str(exc)})

        retired_count = len(retired_cids)
        post_retire = _run_post_retire_hooks(
            repo_root=resolved_repo,
            ops_dir=retire_ops_dir,
            wave_id=wave_id_arg,
            retired_cids=retired_cids,
            dry_run=dry_run_flag,
            context={
                "mode": "manifest",
                "manifest": str(manifest_path),
                "shifts_dir": shifts_dir_arg,
                "rollback_budget": bool(getattr(args, "rollback_budget", False)),
                "actual_usd": getattr(args, "actual_usd", None),
                "skip_worktree_cleanup": bool(getattr(args, "no_worktree_cleanup", False)),
            },
        )
        payload = {
            "manifest": str(manifest_path),
            "dry_run": dry_run_flag,
            "lanes": lanes,
            "retired_count": retired_count,
            "errors": errors,
            "post_retire": post_retire,
        }
        if not dry_run_flag and archive_flag and lanes:
            m_archive_cids: list[str] = []
            for lane in lanes:
                if not isinstance(lane, dict):
                    continue
                lane_cid = str(lane.get("conversation_id") or "").strip()
                for c in _extract_confirmed_retired_cids(lane_cid, lane.get("result")):
                    if c not in m_archive_cids:
                        m_archive_cids.append(c)
            if m_archive_cids:
                archived_cards = _archive_retired_card_files(
                    resolved_shifts_dir,
                    m_archive_cids,
                    ops_dir=retire_ops_dir,
                    cascade=False,
                )
                if isinstance(post_retire, dict) and archived_cards:
                    post_retire["archived_cards"] = archived_cards
        if not dry_run_flag and archive_flag and not _should_skip_auto_reap(args):
            try:
                ob._best_effort_reap_orphans(
                    shifts_dir=shifts_dir_arg,
                    repo_root=str(resolved_repo or ""),
                    dry_run=False,
                )
            except Exception as exc:
                _log_degraded_hook("auto_reap_orphans", exc, ops_dir=retire_ops_dir)
        print(json.dumps(payload), flush=True)
        return 1 if errors else 0

    if dry_run_flag:
        print(
            json.dumps(
                {
                    "conversation_id": cid_arg,
                    "dry_run": True,
                    "planned_archive": archive_flag,
                    "planned_recursive": recursive_flag,
                }
            ),
            flush=True,
        )
        return 0

    result = _call_retire_tree(cid_arg, manifest_path_val=manifest_arg)
    ops_dir_arg = str(getattr(args, "ops_dir", "") or "").strip() or None
    res_id = str(getattr(args, "budget_reservation_id", "") or "").strip()
    retired_card: dict[str, Any] = {}
    try:
        s_dir = ob._resolve_shifts_dir_for_manifest({}, shifts_dir=shifts_dir_arg, repo_root=repo_root_arg)
        if s_dir is not None:
            retired_card = _read_shift_card_active_or_legacy(s_dir, cid_arg)
            if not retired_card:
                cards = _merge_active_shift_cards_map(s_dir, ob._load_shift_cards_map(s_dir))
                retired_card = ob._safe_dict(cards.get(cid_arg))
            if not res_id:
                res_id = str(retired_card.get("budget_reservation_id") or "").strip()
    except Exception:
        retired_card = _read_shift_card_active_or_legacy(resolved_shifts_dir, cid_arg)
    retire_ops_dir = (
        pathlib.Path(ops_dir_arg)
        if ops_dir_arg
        else ((pathlib.Path(repo_root_arg) / ".ops") if repo_root_arg else (pathlib.Path.cwd() / ".ops"))
    )
    rollback_flag = bool(getattr(args, "rollback_budget", False))
    actual_usd_arg = getattr(args, "actual_usd", None)
    delegation_mode = str(
        retired_card.get("delegation_mode")
        or retired_card.get("chosen_arm")
        or retired_card.get("selection_chosen_role")
        or retired_card.get("composable_role")
        or retired_card.get("role")
        or "unknown"
    ).strip() or "unknown"
    bridge = ob._make_stigmergic_bridge(
        retire_ops_dir,
        use_jev=not bool(getattr(args, "no_jev", False)),
    )
    if bridge is not None:
        try:
            bridge.post_retire_settle(
                {"conversation_id": cid_arg, "reservation_id": res_id},
                delegation_mode,
                passed=not rollback_flag,
                task_key=cid_arg or None,
            )
        except BaseException as exc:
            if ob._is_budget_or_leakage_error(exc):
                raise
            print(f"[stigmergic-bridge] warn: post_retire_settle failed ({exc})", file=sys.stderr, flush=True)
    confirmed_cids = _extract_confirmed_retired_cids(cid_arg, result)
    post_retire_res = _run_post_retire_hooks(
        repo_root=resolved_repo,
        ops_dir=retire_ops_dir,
        wave_id=wave_id_arg,
        retired_cids=confirmed_cids,
        slot=slot_arg,
        dry_run=dry_run_flag,
        context={
            "mode": "single_cid",
            "reservation_id": res_id,
            "actual_usd": actual_usd_arg,
            "rollback_budget": rollback_flag,
            "shifts_dir": shifts_dir_arg,
            "role": delegation_mode,
            "retired_card": retired_card,
            "skip_worktree_cleanup": bool(getattr(args, "no_worktree_cleanup", False)),
        },
    )
    if isinstance(result, dict):
        result["post_retire"] = post_retire_res
    if not dry_run_flag and archive_flag is not False:
        archived_cards = _archive_retired_card_files(
            resolved_shifts_dir,
            confirmed_cids,
            ops_dir=retire_ops_dir,
            cascade=False,
        )
        if isinstance(post_retire_res, dict) and archived_cards:
            post_retire_res["archived_cards"] = archived_cards
    if not dry_run_flag and archive_flag is not False and not _should_skip_auto_reap(args):
        try:
            ob._best_effort_reap_orphans(
                shifts_dir=shifts_dir_arg,
                repo_root=str(resolved_repo or ""),
                dry_run=dry_run_flag,
            )
        except Exception as exc:
            _log_degraded_hook("auto_reap_orphans", exc, ops_dir=retire_ops_dir)
    verbose_flag = bool(getattr(args, "verbose", False))
    out_payload = result if verbose_flag else _slim_retire_output(result)
    print(json.dumps(out_payload), flush=True)
    custody_failed = (
        isinstance(post_retire_res, dict)
        and isinstance(post_retire_res.get("backlog_custody_transfer"), dict)
        and post_retire_res["backlog_custody_transfer"].get("ok") is False
    )
    return 1 if (result.get("descendant_errors") or custody_failed) else 0


def cmd_close_wave(args: argparse.Namespace) -> int:
    ob = resolve_org_bus()
    rc = ob.org_bus_supervisor.cmd_close_wave(
        args,
        snapshot_fn=ob.collect_live_shift_snapshot,
        validate_packet_fn=ob.validate_json_packet,
        call_cs_fn=ob.call_cs,
        load_config_fn=ob.config_loader.load_config,
        resolve_paths_fn=ob.config_loader.resolve_paths,
        resolve_shift_budgets_fn=ob.config_loader.resolve_shift_budgets,
        resolve_shifts_dir_fn=ob._resolve_shifts_dir_for_manifest,
    )
    if rc == 0 and not bool(getattr(args, "dry_run", False)):
        ob._best_effort_reap_orphans(
            shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
            repo_root=str(getattr(args, "repo_root", "") or ""),
            dry_run=False,
        )
    if rc == 0 and not bool(getattr(args, "dry_run", False)) and not getattr(args, "_consolidation_ran", False):
        try:
            from fractalpus.bus.close_wave import run_post_wave_consolidation
            args._consolidation_ran = True
            run_post_wave_consolidation(args)
        except ImportError:
            pass
    return rc


def cmd_rotate_shift(args: argparse.Namespace) -> int:
    ob = resolve_org_bus()
    auto_archive = bool(getattr(args, "auto_archive", False))
    no_retire = bool(getattr(args, "no_retire", False))
    archive_arg = getattr(args, "archive", None)
    recursive_arg = getattr(args, "recursive", None)
    if auto_archive and (no_retire or archive_arg is False):
        conflicts = ["--auto-archive"]
        if no_retire:
            conflicts.append("--no-retire")
        if archive_arg is False:
            conflicts.append("--no-archive")
        print(
            json.dumps({
                "error": f"Conflicting flags: {', '.join(conflicts)} cannot be combined.",
                "conflicting_flags": conflicts,
            }),
            file=sys.stderr,
            flush=True,
        )
        return 2
    if archive_arg is None:
        args.archive = True
    if recursive_arg is None:
        args.recursive = False
    rc = ob.org_bus_supervisor.cmd_rotate_shift(
        args,
        normalize_bus_level_fn=ob.normalize_bus_level,
        format_level_display_fn=ob._format_level_display,
        snapshot_fn=ob.collect_live_shift_snapshot,
        validate_packet_fn=ob.validate_json_packet,
        call_cs_fn=ob.call_cs,
        load_config_fn=ob.config_loader.load_config,
        resolve_paths_fn=ob.config_loader.resolve_paths,
        resolve_shift_budgets_fn=ob.config_loader.resolve_shift_budgets,
        resolve_shifts_dir_fn=ob._resolve_shifts_dir_for_manifest,
    )
    if rc == 0 and not bool(getattr(args, "dry_run", False)):
        ops_dir_raw = str(getattr(args, "ops_dir", "") or "").strip()
        rollup_dir_raw = str(getattr(args, "rollup_dir", "") or "").strip()
        rollup_base: pathlib.Path | str | None = (
            rollup_dir_raw
            if rollup_dir_raw
            else (pathlib.Path(ops_dir_raw) / "memory_rollups" if ops_dir_raw else None)
        )
        shift_id = str(getattr(args, "shift_id", "") or "shift").strip() or "shift"
        intent = str(getattr(args, "intent", "") or "").strip()
        reasons = [str(r) for r in ob._safe_list(getattr(args, "trigger_reason", [])) if str(r).strip()]
        next_moves = [str(m) for m in ob._safe_list(getattr(args, "next_move", [])) if str(m).strip()]
        summary_parts = [f"Rotated shift {shift_id}"]
        if intent:
            summary_parts.append(f"intent={intent}")
        if reasons:
            summary_parts.append(f"reasons={', '.join(reasons)}")
        if next_moves:
            summary_parts.append(f"next={'; '.join(next_moves[:3])}")
        episode_summary = " | ".join(summary_parts)
        try:
            ob.emit_shift_memory_rollup(
                shift_id,
                {
                    "summary": episode_summary,
                    "tags": [
                        "rotate_shift",
                        str(getattr(args, "role_level", "L0") or "L0"),
                        str(getattr(args, "trigger_level", "yellow") or "yellow"),
                    ],
                },
                base_dir=rollup_base,
            )
        except Exception:
            pass
        _cap_ops_dir = (
            pathlib.Path(ops_dir_raw)
            if ops_dir_raw
            else (pathlib.Path(str(getattr(args, "repo_root", "") or pathlib.Path.cwd())) / ".ops")
        )
        _cap_repo_root = pathlib.Path(str(getattr(args, "repo_root", "") or pathlib.Path.cwd()))
        _cap_invariants = [{"text": episode_summary[:240], "depends_on": []}]
        try:
            from fractalpus.supervisor.lifecycle import collect_board_and_autopilot_health
            _health = collect_board_and_autopilot_health(_cap_ops_dir)
            if isinstance(_health, dict):
                _board = _health.get("board_audit") if isinstance(_health.get("board_audit"), dict) else {}
                _auto = _health.get("autopilot") if isinstance(_health.get("autopilot"), dict) else {}
                _subsystems = _auto.get("active_subsystems") or _auto.get("subsystems")
                _subsystems_str = ",".join(str(s) for s in _subsystems) if isinstance(_subsystems, (list, tuple)) else str(_subsystems or "")
                _cap_invariants.append({
                    "text": (
                        f"board_audit: findings={_board.get('total_findings', _board.get('findings'))} "
                        f"stale_in_progress={_board.get('stale_in_progress')} "
                        f"starved_mega_epics={_board.get('starved_mega_epics')} "
                        f"age_s={_board.get('age_seconds', _board.get('age_s'))} stale={_board.get('stale')}"
                    ),
                    "depends_on": [],
                })
                _cap_invariants.append({
                    "text": (
                        f"autopilot: status={_auto.get('status')} "
                        f"alive={_auto.get('alive')} pid={_auto.get('pid')} "
                        f"subsystems={_subsystems_str} "
                        f"(lights-out default; no manual multi-CoS farms)"
                    ),
                    "depends_on": [],
                })
        except Exception:
            pass
        ob._build_and_save_shift_capsule(
            ops_dir=_cap_ops_dir,
            repo_root=_cap_repo_root,
            scope_id=shift_id,
            wave_id=str(getattr(args, "wave_id", "") or shift_id),
            covered_files=[],
            invariants=_cap_invariants,
            memory_query=intent or shift_id,
        )
        blind_queue = str(getattr(args, "blind_excerpt_queue", "") or "").strip()
        if blind_queue:
            try:
                ob.export_blind_excerpt_packet(
                    episode_summary,
                    queue_path=blind_queue,
                    metadata={
                        "shift_id": shift_id,
                        "role_level": str(getattr(args, "role_level", "L0") or "L0"),
                        "trigger_level": str(getattr(args, "trigger_level", "yellow") or "yellow"),
                    },
                )
            except Exception:
                pass
    return rc


def _cmd_retire(args):
    ops_dir_raw = str(getattr(args, "ops_dir", "") or "").strip()
    repo_root_raw = str(getattr(args, "repo_root", "") or "").strip()
    resolved_repo = pathlib.Path(repo_root_raw) if repo_root_raw else pathlib.Path.cwd()
    ops_dir = pathlib.Path(ops_dir_raw) if ops_dir_raw else (resolved_repo / ".ops")
    dry_run = bool(getattr(args, "dry_run", False))
    target_hint = (
        str(getattr(args, "conversation_id", "") or "").strip()
        or str(getattr(args, "slot", "") or "").strip()
        or str(getattr(args, "manifest", "") or "").strip()
        or ("all_completed" if getattr(args, "all_completed", False) else "batch")
    )
    rc: int = 1
    err_text: str | None = None
    try:
        rc = cmd_retire(args)
        return rc
    except Exception as exc:
        err_text = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        ok = err_text is None and int(rc or 0) == 0 and not dry_run
        after_val = (
            f"error={err_text}"
            if err_text is not None
            else (f"dry_run:rc={rc}" if dry_run else f"rc={rc}")
        )
        detail_payload: dict[str, Any] = {"rc": rc, "target": target_hint, "dry_run": dry_run}
        if err_text is not None:
            detail_payload["error"] = err_text
        _emit_bus_decision_effect(
            organ_id="fractalpus.bus.retire",
            action="retire",
            consumer_id="fractalpus.bus.retire.cmd_retire",
            activation_mechanism="cli_bus_retire",
            before=f"target={target_hint}",
            after=after_val,
            receipt_id=f"retire:{target_hint}:{after_val}",
            effective=ok,
            ops_dir=ops_dir,
            detail=detail_payload,
        )


def _cmd_prune_cards(args):
    ops_dir_raw = str(getattr(args, "ops_dir", "") or "").strip()
    repo_root_raw = str(getattr(args, "repo_root", "") or "").strip()
    resolved_repo = pathlib.Path(repo_root_raw) if repo_root_raw else pathlib.Path.cwd()
    ops_dir = pathlib.Path(ops_dir_raw) if ops_dir_raw else (resolved_repo / ".ops")
    dry_run = bool(getattr(args, "dry_run", False))
    rc: int = 1
    err_text: str | None = None
    try:
        rc = resolve_org_bus().cmd_prune_cards(args)
        return rc
    except Exception as exc:
        err_text = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        ok = err_text is None and int(rc or 0) == 0 and not dry_run
        after_val = f"error={err_text}" if err_text is not None else f"rc={rc}"
        detail_payload: dict[str, Any] = {"rc": rc, "dry_run": dry_run}
        if err_text is not None:
            detail_payload["error"] = err_text
        _emit_bus_decision_effect(
            organ_id="fractalpus.bus.retire",
            action="prune_cards",
            consumer_id="fractalpus.bus.retire.cmd_prune_cards",
            activation_mechanism="cli_bus_prune_cards",
            before=f"prune_cards:dry_run={dry_run}",
            after=after_val,
            receipt_id=f"prune_cards:{after_val}:dry_run={dry_run}",
            effective=ok,
            ops_dir=ops_dir,
            detail=detail_payload,
        )


@register_bus_command(
    ("retire", "prune-cards"),
    help="Retire completed conversations and prune shift cards",
)
def register_retire_commands(subparsers, org_bus_mod=None):
    p_prune = subparsers.add_parser("prune-cards", allow_abbrev=False, help="Backfill retired=true and active=false on archived or [SHIFT-ENDED] shift cards")
    p_prune.add_argument("--shifts-dir", default="", help="Override shifts index directory")
    p_prune.add_argument("--repo-root", default="", help="Workspace root hint for shift card lookup")
    p_prune.add_argument("--dry-run", action="store_true", help="Report cards that would be updated without modifying them")
    p_prune.add_argument("--json", action="store_true", help="No-op compat flag; stdout is always JSON")
    p_prune.set_defaults(func=_cmd_prune_cards)

    p_retire = subparsers.add_parser("retire", allow_abbrev=False)
    p_retire.add_argument("--conversation-id", "--cid", dest="conversation_id", default="")
    p_retire.add_argument(
        "--cids",
        dest="cids",
        nargs="+",
        action="extend",
        default=None,
        help="Batch conversation IDs to retire (space- or comma-separated)",
    )
    p_retire.add_argument(
        "positional_cids",
        nargs="*",
        metavar="conversation_id",
        help="Optional positional conversation ID(s) to retire (space- or comma-separated)",
    )
    p_retire.add_argument("--slot", default="", help="Resolve conversation_id from shift cards or manifest by slot name")
    p_retire.add_argument("--all-completed", action="store_true", help="Retire/archive all non-retired cards with valid DONE sentinel or [SHIFT-ENDED] title")
    p_retire.add_argument("--archive", dest="archive", action="store_true")
    p_retire.add_argument("--no-archive", dest="archive", action="store_false")
    p_retire.add_argument("--recursive", dest="recursive", action="store_true")
    p_retire.add_argument("--no-recursive", "--no-cascade", dest="recursive", action="store_false")
    p_retire.add_argument(
        "--cascade-active",
        dest="cascade_active",
        action="store_true",
        default=False,
        help="Explicitly opt in to cascading retirement into live RUNNING children",
    )
    p_retire.add_argument(
        "--exclude-cid",
        dest="exclude_cid",
        action="append",
        default=[],
        help="Repeatable conversation ID to exclude from cascading retirement",
    )
    p_retire.add_argument(
        "--no-reap-orphans",
        dest="reap_orphans",
        action="store_false",
        default=True,
        help="Skip automatic lightweight orphan reaping after retire",
    )
    p_retire.add_argument(
        "--no-worktree-cleanup",
        dest="no_worktree_cleanup",
        action="store_true",
        default=False,
        help="Skip automatic worktree pool cleanup after retire",
    )
    p_retire.add_argument("--prefix", default="[SHIFT-ENDED]")
    p_retire.add_argument("--repo-root", default="", help="Optional repository root hint for locating shift cards")
    p_retire.add_argument("--shifts-dir", default="", help="Optional override shifts index directory")
    p_retire.add_argument("--manifest", default="", help="Optional manifest JSON path for locating linked shift cards or batch-retiring lanes")
    p_retire.add_argument("--dry-run", action="store_true", help="Report planned retirements without mutating/archiving")
    p_retire.add_argument("--budget-reservation-id", default="", help="Optional BudgetLedger reservation ID to settle on retire")
    p_retire.add_argument("--actual-usd", type=float, default=None, help="Optional actual USD spend to commit on retire")
    p_retire.add_argument("--rollback-budget", action="store_true", help="Roll back the budget reservation instead of committing")
    p_retire.add_argument("--ops-dir", default="", help="Optional .ops runtime directory for BudgetLedger resolution")
    p_retire.add_argument("--no-jev", action="store_true", help="Disable Jev System-1 scoring in stigmergic bridge")
    p_retire.add_argument("--verbose", action="store_true", default=False, help="Emit full post_retire telemetry blob instead of compact summary")
    p_retire.set_defaults(func=_cmd_retire, archive=True, recursive=None)
