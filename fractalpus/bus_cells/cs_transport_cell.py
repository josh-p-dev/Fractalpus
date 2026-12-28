"""ConversationService HTTP transport, backpressure state, and SendMessage wrapper."""

from __future__ import annotations

from ._shared import (
    Any,
    ErrorClass,
    _atomic_write_json,
    _manifest_file_lock,
    classify_error,
    datetime,
    get_org_bus,
    json,
    os,
    pathlib,
    re,
    time,
    timezone,
    urllib,
)


from fractalpus.effective_work import PLUMBING_CS_METHODS

_PLUMBING_CS_METHODS = PLUMBING_CS_METHODS


def _emit_cell_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool | None = None,
    plumbing: bool = False,
    execution_mode: str = "live",
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.bus_cells.cs_transport_cell"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    eff_detail: dict[str, Any] = {"action": action, **(detail or {})}
    if plumbing:
        effective = False
        is_crashed = False
        eff_detail["plumbing"] = True
        eff_detail["operational_credit"] = 0.0
    else:
        is_crashed = (not effective) if crashed is None else bool(crashed)
    effectiveness_state = "outcome_verified" if effective else "executed"
    eff_detail["execution_mode"] = execution_mode
    eff_detail["effectiveness_state"] = effectiveness_state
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
        "execution_mode": execution_mode,
        "effectiveness_state": effectiveness_state,
        "crash_count": 1 if is_crashed else 0,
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
            phase=f"bus_cells:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail=eff_detail,
            ops_dir=eff_ops,
        )
    except Exception:
        return None


class ConversationServiceError(RuntimeError):
    """HTTP error from ConversationService preserving status_code and retry_after_s."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after_s: float | None = None,
        method: str = "",
        body: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_s = retry_after_s
        self.method = method
        self.body = body


def _cs_backpressure_path(ops_dir: pathlib.Path | str | None = None) -> pathlib.Path:
    base = pathlib.Path(ops_dir) if ops_dir is not None else pathlib.Path(".ops")
    return base / "cs_backpressure.json"


def record_cs_backpressure(
    *,
    status_code: int,
    retry_after_s: float | None = None,
    ops_dir: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Persist shared cooldown/backpressure state in `.ops/cs_backpressure.json`."""
    bp_path = _cs_backpressure_path(ops_dir)
    bp_path.parent.mkdir(parents=True, exist_ok=True)
    cooldown = max(1.0, float(retry_after_s)) if retry_after_s is not None else (60.0 if status_code == 402 else 15.0)
    now = time.time()
    state = {
        "status_code": int(status_code),
        "retry_after_s": cooldown,
        "cooldown_until_epoch": now + cooldown,
        "updated_utc": datetime.now(timezone.utc).isoformat(),
    }
    with _manifest_file_lock(bp_path.with_suffix(".lock")):
        _atomic_write_json(bp_path, state)
    _emit_cell_decision_effect(
        action="record_cs_backpressure",
        consumer_id="org_bus.backpressure_consumer",
        activation_mechanism="scripts/org_bus.py:record_cs_backpressure",
        before="no_cooldown",
        after=f"cooldown:{cooldown}s:http_{status_code}",
        receipt_id=f"bp:{status_code}:{int(now)}",
        effective=True,
        ops_dir=bp_path.parent,
    )
    return state


def check_cs_backpressure(*, ops_dir: pathlib.Path | str | None = None) -> float:
    """Return remaining cooldown seconds if `.ops/cs_backpressure.json` is active, else 0.0."""
    bp_path = _cs_backpressure_path(ops_dir)
    if not bp_path.is_file():
        return 0.0
    try:
        with _manifest_file_lock(bp_path.with_suffix(".lock")):
            data = json.loads(bp_path.read_text(encoding="utf-8-sig"))
        until = float(data.get("cooldown_until_epoch") or 0.0)
        return max(0.0, until - time.time())
    except Exception:
        return 0.0


def _cs_endpoint_path(ops_dir: pathlib.Path | str | None = None) -> pathlib.Path:
    override = os.environ.get("FRACTALPUS_CS_ENDPOINT_FILE", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    if ops_dir is not None:
        return pathlib.Path(ops_dir) / ".cs_endpoint.json"
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        return pathlib.Path(env_ops).expanduser() / ".cs_endpoint.json"
    return pathlib.Path(".ops") / ".cs_endpoint.json"


def publish_cs_endpoint(
    address: str,
    csrf_token: str,
    *,
    ops_dir: pathlib.Path | str | None = None,
) -> bool:
    """Publish live ConversationService address+CSRF to private `.ops/.cs_endpoint.json` when changed."""
    addr = str(address or "").strip()
    csrf = str(csrf_token or "").strip()
    if not addr or not csrf:
        return False
    if os.environ.get("PYTEST_CURRENT_TEST") and ops_dir is None and not os.environ.get("FRACTALPUS_CS_ENDPOINT_FILE"):
        return False
    ep_path = _cs_endpoint_path(ops_dir)
    if ops_dir is None and not os.environ.get("FRACTALPUS_CS_ENDPOINT_FILE") and not ep_path.parent.is_dir():
        return False
    try:
        if ep_path.is_file():
            existing = json.loads(ep_path.read_text(encoding="utf-8-sig"))
            if (
                isinstance(existing, dict)
                and str(existing.get("address") or "").strip() == addr
                and str(existing.get("token") or "").strip() == csrf
            ):
                return False
        ep_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "address": addr,
            "token": csrf,
            "updated_epoch": time.time(),
            "updated_utc": datetime.now(timezone.utc).isoformat(),
        }
        with _manifest_file_lock(ep_path.with_suffix(".lock")):
            _atomic_write_json(ep_path, payload)
        if os.name != "nt":
            try:
                os.chmod(ep_path, 0o600)
            except OSError:
                pass
        return True
    except Exception:
        return False


def load_fresh_cs_endpoint(
    *,
    ops_dir: pathlib.Path | str | None = None,
) -> tuple[str, str]:
    """Load refreshed ConversationService `(address, csrf_token)` from `.ops/.cs_endpoint.json`."""
    ep_path = _cs_endpoint_path(ops_dir)
    if not ep_path.is_file():
        return "", ""
    try:
        data = json.loads(ep_path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            return "", ""
        addr = str(data.get("address") or "").strip()
        csrf = str(data.get("token") or "").strip()
        if addr and csrf:
            return addr, csrf
    except Exception:
        pass
    return "", ""


def _refresh_cs_credentials(
    failed_addr: str,
    failed_csrf: str,
    *,
    ops_dir: pathlib.Path | str | None = None,
) -> tuple[str, str]:
    """Return a strictly fresher `(addr, csrf)` if Antigravity restarted and published a new endpoint."""
    fresh_addr, fresh_csrf = load_fresh_cs_endpoint(ops_dir=ops_dir)
    if fresh_addr and fresh_csrf and (fresh_addr != failed_addr or fresh_csrf != failed_csrf):
        os.environ["ANTIGRAVITY_LS_ADDRESS"] = fresh_addr
        os.environ["ANTIGRAVITY_CSRF_TOKEN"] = fresh_csrf
        return fresh_addr, fresh_csrf
    return "", ""


def call_cs(
    method: str,
    payload: dict[str, Any],
    *,
    timeout: float = 30.0,
    ops_dir: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not csrf:
        fresh_addr, fresh_csrf = load_fresh_cs_endpoint(ops_dir=ops_dir)
        if fresh_addr and fresh_csrf:
            addr, csrf = fresh_addr, fresh_csrf
            os.environ["ANTIGRAVITY_LS_ADDRESS"] = addr
            os.environ["ANTIGRAVITY_CSRF_TOKEN"] = csrf
    if not addr or not csrf:
        raise RuntimeError("ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN missing in environment.")

    def _build_req(target_addr: str, target_csrf: str) -> urllib.request.Request:
        url = f"http://{target_addr}/product.v1.ConversationService/{method}"
        return urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": target_csrf,
            },
            method="POST",
        )

    eff_timeout = max(0.1, float(timeout))
    ob = get_org_bus()
    cs_circuit_name = ob._CS_CIRCUIT_NAME
    registry = ob.get_cs_circuit_registry()
    refreshed_once = False
    while True:
        req = _build_req(addr, csrf)
        permit = registry.acquire(cs_circuit_name, key=method) if registry is not None else None
        outcome_recorded = False
        try:
            with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))
            if registry is not None:
                registry.record_success(cs_circuit_name, key=method, permit=permit)
                outcome_recorded = True
            publish_cs_endpoint(addr, csrf, ops_dir=ops_dir)
            is_plumbing = method in _PLUMBING_CS_METHODS
            _emit_cell_decision_effect(
                action="call_cs",
                consumer_id="org_bus.cs_rpc_consumer",
                activation_mechanism="scripts/org_bus.py:call_cs",
                before=f"rpc_pending:{method}",
                after=f"rpc_ok:{method}",
                receipt_id=f"cs:{method}",
                effective=not is_plumbing,
                crashed=False,
                plumbing=is_plumbing,
                detail={
                    "method": method,
                    **({"plumbing": True, "operational_credit": 0.0} if is_plumbing else {}),
                },
            )
            return parsed
        except urllib.error.HTTPError as exc:
            if not refreshed_once and exc.code in (401, 403):
                fresh_addr, fresh_csrf = _refresh_cs_credentials(addr, csrf, ops_dir=ops_dir)
                if fresh_addr and fresh_csrf:
                    if registry is not None and permit is not None:
                        registry.release_without_outcome(permit)
                        outcome_recorded = True
                    addr, csrf = fresh_addr, fresh_csrf
                    refreshed_once = True
                    continue
            if registry is not None and classify_error is not None:
                if exc.code == 404:
                    # Expected entity-level 404 (e.g., SendMessage target gone) must not trip
                    # the shared ConversationService circuit breaker.
                    if permit is not None:
                        registry.release_without_outcome(permit)
                        outcome_recorded = True
                else:
                    retry_after_s = ob._parse_retry_after_header(exc)
                    if exc.code in (429, 402):
                        ob.record_cs_backpressure(status_code=exc.code, retry_after_s=retry_after_s)
                    err_class = classify_error(exc, status_code=exc.code)
                    registry.record_failure(
                        cs_circuit_name,
                        err_class,
                        key=method,
                        retry_after_s=retry_after_s,
                        permit=permit,
                    )
                    outcome_recorded = True
            else:
                retry_after_s = ob._parse_retry_after_header(exc)
                if exc.code in (429, 402):
                    ob.record_cs_backpressure(status_code=exc.code, retry_after_s=retry_after_s)
            body = exc.read().decode("utf-8", errors="replace")
            _emit_cell_decision_effect(
                action="call_cs",
                consumer_id="org_bus.cs_rpc_consumer",
                activation_mechanism="scripts/org_bus.py:call_cs",
                before=f"rpc_pending:{method}",
                after=f"rpc_http_{exc.code}:{method}",
                receipt_id=f"cs:{method}:http_{exc.code}",
                effective=False,
                detail={"http_status": int(exc.code)},
            )
            raise ConversationServiceError(
                f"ConversationService/{method} HTTP {exc.code}: {body}",
                status_code=exc.code,
                retry_after_s=ob._parse_retry_after_header(exc),
                method=method,
                body=body,
            ) from exc
        except (TimeoutError, urllib.error.URLError, OSError) as exc:
            if not refreshed_once:
                fresh_addr, fresh_csrf = _refresh_cs_credentials(addr, csrf, ops_dir=ops_dir)
                if fresh_addr and fresh_csrf:
                    if registry is not None and permit is not None:
                        registry.release_without_outcome(permit)
                        outcome_recorded = True
                    addr, csrf = fresh_addr, fresh_csrf
                    refreshed_once = True
                    continue
            if registry is not None and ErrorClass is not None:
                registry.record_failure(
                    cs_circuit_name,
                    ErrorClass.TRANSIENT,
                    key=method,
                    permit=permit,
                )
                outcome_recorded = True
            _emit_cell_decision_effect(
                action="call_cs",
                consumer_id="org_bus.cs_rpc_consumer",
                activation_mechanism="scripts/org_bus.py:call_cs",
                before=f"rpc_pending:{method}",
                after=f"rpc_error:{type(exc).__name__}:{method}",
                receipt_id=f"cs:{method}:err",
                effective=False,
                detail={"error_type": type(exc).__name__},
            )
            raise
        finally:
            if registry is not None and permit is not None and not outcome_recorded:
                registry.release_without_outcome(permit)


_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _warn_non_uuid_cid(cid: str, *, context: str = "") -> str | None:
    clean = str(cid or "").strip()
    if not clean or _UUID_RE.match(clean):
        return None
    ctx = f" ({context})" if context else ""
    return (
        f"WARNING: non-UUID conversation_id target {clean!r}{ctx}; "
        "slot names are not valid ConversationService UUIDs."
    )


def send_conversation_message(
    cid: str,
    text: str,
    *,
    timeout: float = 5.0,
    inbox_dir: pathlib.Path | str | None = None,
    allow_file_inbox: bool = True,
) -> dict[str, Any]:
    """Send a single message to an active conversation via ConversationService.

    On HTTP 404 (host RPC endpoint missing):
    - When ``allow_file_inbox=True`` (default), persists the message to the durable
      file inbox and returns a structured receipt with ``sent=False``,
      ``transport='durable_inbox'``, ``http_status=404``, ``fallback_used=True``,
      and ``queued=True``.
    - When ``allow_file_inbox=False``, returns a crisp JSON diagnostic with
      ``sent=False``, ``http_status=404``, ``diagnostic``, and ``hint`` without
      writing to the file inbox.
    Any other exception is re-raised.
    """
    ob = get_org_bus()
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        raise ValueError("conversation_id must be a non-empty string.")
    if not ob._is_nonempty_str(text):
        raise ValueError("message text must be a non-empty string.")
    _warn_non_uuid_cid(clean_cid, context="send_conversation_message")
    try:
        resp = ob.call_cs(
            "SendMessage",
            {
                "conversationId": clean_cid,
                "message": [{"text": str(text)}],
            },
            timeout=timeout,
        )
    except Exception as exc:
        err_text = str(exc)
        if ob._parse_http_status(err_text) == 404 or getattr(exc, "code", None) == 404:
            if allow_file_inbox:
                sentinel_path = ob.write_durable_inbox_sentinel(
                    clean_cid,
                    text,
                    error=err_text,
                    http_status=404,
                    inbox_dir=inbox_dir,
                )
                _emit_cell_decision_effect(
                    action="send_conversation_message",
                    consumer_id="org_bus.message_delivery_consumer",
                    activation_mechanism="scripts/org_bus.py:send_conversation_message",
                    before="unsent",
                    after="delivered:durable_inbox",
                    receipt_id=f"msg:{clean_cid}:durable_inbox",
                    effective=True,
                )
                return {
                    "conversation_id": clean_cid,
                    "sent": False,
                    "transport": "durable_inbox",
                    "http_status": 404,
                    "fallback_used": True,
                    "queued": True,
                    "error": err_text,
                    "diagnostic": (
                        "ConversationService.SendMessage returned HTTP 404 (host RPC endpoint unavailable); "
                        "queued in durable file inbox."
                    ),
                    "hint": (
                        "Use the built-in send_message tool for live coordinator-to-worker messaging, "
                        "or pass --no-file-inbox to fail fast without queuing."
                    ),
                    "inbox_path": str(sentinel_path),
                    "response": {},
                }
            _emit_cell_decision_effect(
                action="send_conversation_message",
                consumer_id="org_bus.message_delivery_consumer",
                activation_mechanism="scripts/org_bus.py:send_conversation_message",
                before="unsent",
                after="failed:http_404",
                receipt_id=f"msg:{clean_cid}:http_404",
                effective=False,
            )
            return {
                "conversation_id": clean_cid,
                "sent": False,
                "transport": "rpc:SendMessage",
                "http_status": 404,
                "fallback_used": False,
                "queued": False,
                "error": err_text,
                "diagnostic": (
                    "ConversationService.SendMessage returned HTTP 404 (host RPC endpoint unavailable)."
                ),
                "hint": (
                    "Use the built-in send_message tool for live coordinator-to-worker messaging, "
                    "or pass --file-inbox if durable file-inbox fallback is explicitly desired."
                ),
                "response": {},
            }
        raise
    _emit_cell_decision_effect(
        action="send_conversation_message",
        consumer_id="org_bus.message_delivery_consumer",
        activation_mechanism="scripts/org_bus.py:send_conversation_message",
        before="unsent",
        after="delivered:rpc:SendMessage",
        receipt_id=f"msg:{clean_cid}:rpc:SendMessage",
        effective=True,
    )
    return {
        "conversation_id": clean_cid,
        "sent": True,
        "transport": "rpc:SendMessage",
        "http_status": 200,
        "fallback_used": False,
        "queued": False,
        "error": None,
        "response": resp,
    }
