"""Keep-alive loopback Connect-RPC transport and fast conversation retire."""
from __future__ import annotations

import http.client
from collections.abc import Callable, Sequence
import json
import pathlib
import threading
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from fractalpus.bus.retire_cells.cards import (
    _archive_retired_card_files,
    _read_shift_card_active_or_legacy,
)
from fractalpus.bus.retire_cells.common import (
    _finalize_budget_reservation_on_retire,
    _log_degraded_hook,
    _read_json_dict_safe,
    _utc_now_iso,
)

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
    resolve_org_bus_fn: Any = None,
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
            if resolve_org_bus_fn is None:
                from fractalpus.bus import resolve_org_bus as _default_resolve_org_bus

                resolve_org_bus_fn = _default_resolve_org_bus
            ob = resolve_org_bus_fn()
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
