# Epic B-2 (`#398`, Refs `#314`) — Multi-Agent Isolated Computer-Use Pool

Module: `fractalpus/cul_pool.py` (pure Python 3.10+ stdlib, thread-safe isolated session pool).

## 1. Overview & Problem Statement

Running 100+ concurrent computer-use agents against a single shared physical mouse cursor and keyboard causes input collisions, race conditions, and unattributable side effects. When an agent stalls, expires, or is revoked, late actions can also corrupt a subsequent session if callers are not fenced.

`CulSessionPool` provides a single stdlib-only coordination layer that guarantees:

- **Zero physical cursor contention** for 100+ concurrent agents on isolated backends (`physical_cursor_shared=False`).
- **Hard-enforced host exclusivity** (`max_concurrency=1`) whenever a caller explicitly targets the local host desktop.
- **Monotonic fencing tokens** paired with monotonic-clock TTL enforcement so stale, expired, released, revoked, wrong, or unknown tokens always fail closed.
- **Global atomic kill switch** that revokes all active leases immediately and writes durable JSONL revocation receipts.
- **Honest non-abstained telemetry** so abstained traffic cannot mask an unhealthy pool.

## 2. Architecture Diagram

```mermaid
flowchart TD
    Agents["100+ Concurrent Agents (parallel workers)"]

    subgraph Pool["CulSessionPool (single threading.RLock + threading.Condition)"]
        direction TB
        KS["Kill-Switch Gate (.ops/cul_kill_switch + internal flag)"]
        Fence["Monotonic Fencing Tokens & TTL (time.monotonic())"]
        Leases["Active Lease Table & Tombstones"]
        Telemetry["Durable Telemetry JSONL (.ops/cul_pool_telemetry.jsonl)"]
    end

    CDP["HeadlessBrowserCdpDriver (cdp://isolated/session_id, max_concurrency=256)"]
    VDisp["VirtualDisplayContainerDriver (vdisp://isolated/session_id/display-n, max_concurrency=256)"]
    Local["LocalDesktopExclusiveDriver (local://host-desktop/exclusive, max_concurrency=1)"]

    Agents -->|"acquire / execute_action / renew / release"| KS
    KS --> Fence
    Fence --> Leases
    Leases --> Telemetry
    Leases -->|"isolated CDP session"| CDP
    Leases -->|"isolated virtual display"| VDisp
    Leases -->|"exclusive host desktop"| Local
```

## 3. Backend Drivers Comparison

All drivers implement the `SessionBackendDriver` protocol and return a `BackendHandle(session_id, backend, display_endpoint, metadata, closed=False)`.

> **Note:** The 3 built-in drivers (`HeadlessBrowserCdpDriver`, `VirtualDisplayContainerDriver`, and `LocalDesktopExclusiveDriver`) are isolated control-plane stubs (no physical OS mouse/keyboard I/O) implementing the `SessionBackendDriver` protocol.

| Backend Name | Driver Class | Endpoint Scheme | Default `max_concurrency` | `physical_cursor_shared` | Isolation Model |
| --- | --- | --- | --- | --- | --- |
| `headless_browser_cdp` | `HeadlessBrowserCdpDriver` | `cdp://isolated/<session_id>` | `256` | `False` | Per-session isolated headless browser CDP target; zero shared physical cursor. |
| `virtual_display_container` | `VirtualDisplayContainerDriver` | `vdisp://isolated/<session_id>/display-<n>` | `256` | `False` | Per-session isolated virtual display container; unique display index `<n>` per session. |
| `local_desktop_exclusive` | `LocalDesktopExclusiveDriver` | `local://host-desktop/exclusive` | `1` (hard-enforced) | `True` | Exclusive single-lease lock over the host desktop; never allows concurrent access. |

## 4. Fencing Token Monotonicity & Stale-Token Rejection

All lease state, fencing counters, tombstones, contention metrics, action counters, and revocation transitions are guarded by a single `threading.RLock` + `threading.Condition`.

- Every `acquire()` issues a strictly increasing `fencing_token` from `_next_fencing_token`.
- Fencing tokens are validated with strict integer type checking (`type(fencing_token) is int`); passing a `bool`, `float`, or any other non-`int` type raises `FencingViolationError`.
- Lease expiry is computed using `time.monotonic()` (or an injected `clock_monotonic` callable), making TTL enforcement immune to wall-clock jumps or NTP jitter.
- `auto_reclaim_expired=True` (default) reclaims expired leases before capacity checks and records their tokens as tombstones.
- Passing a **wrong, expired, released, revoked, or unknown** `fencing_token` to `execute_action()`, `renew()`, or `release()` always raises `FencingViolationError`.
- **Kill-switch vs. fencing precedence:** While the kill switch is active, `execute_action()` and `renew()` raise `KillSwitchTrippedError` before fencing validation. By contrast, `release()` does not check the kill switch and raises `FencingViolationError` on tombstoned (revoked, released, or expired) tokens.
- Exception hierarchy (all inherit `CulPoolError(RuntimeError)`):
  - `KillSwitchTrippedError`
  - `FencingViolationError`
  - `PoolCapacityError`
  - `ExclusiveLeaseContentionError(PoolCapacityError)`
  - `BackendNotFoundError(CulPoolError)`

## 5. Global Atomic Kill Switch

The pool checks both the internal kill-switch flag and the presence of the sentinel file `DEFAULT_KILL_SWITCH_PATH` (`".ops/cul_kill_switch"`, configurable via `kill_switch_path`).

- The check runs **atomically** under the pool lock before every `acquire()`, `execute_action()`, `renew()`, and inside `status()`.
- Calling `trigger_kill_switch(reason="manual_trigger") -> int` sets the internal flag, persists the kill-switch sentinel, **immediately revokes all active leases** (including 100+ concurrent sessions), closes their backend handles, appends durable JSONL revocation receipts with `revoked=True`, and returns the count of revoked leases.
- `is_kill_switch_active() -> bool` reports whether either the internal flag or sentinel file is active.
- While tripped, new `acquire()`, `execute_action()`, and `renew()` calls fail closed with `KillSwitchTrippedError` (taking precedence over fencing validation for `execute_action()` and `renew()`). `release()` does not check the kill switch and raises `FencingViolationError` on tombstoned (revoked, released, or expired) tokens.

## 6. Host-Desktop Exclusivity

`LocalDesktopExclusiveDriver` (`backend="local_desktop_exclusive"`) exposes the host desktop (`local://host-desktop/exclusive`) with a **hard-enforced `max_concurrency=1`**.

- Only one agent can hold a `local_desktop_exclusive` lease at any time.
- Exclusivity is enforced cross-pool in-process via `_GLOBAL_EXCLUSIVE_ENDPOINTS`, preventing multiple `CulSessionPool` instances in the same process from concurrently acquiring `local_desktop_exclusive` on the same host-desktop endpoint.
- A concurrent second `acquire(preferred_backend="local_desktop_exclusive", wait_timeout_sec=...)` waits on the pool `Condition` for up to `wait_timeout_sec`.
- The wait duration is recorded in `contention_wait_ms` metrics (surfaced via `status()`).
- If the lease is still held when `wait_timeout_sec` elapses, the acquire fails closed with `ExclusiveLeaseContentionError` (a subclass of `PoolCapacityError`).

## 7. Honest Non-Abstained Telemetry Receipt Schema

Every action and revocation appends one JSON object per line to `DEFAULT_TELEMETRY_PATH` (`".ops/cul_pool_telemetry.jsonl"`, configurable via `telemetry_path`).

### Required JSONL Keys (12 keys)

| Key | Description |
| --- | --- |
| `timestamp_utc` | UTC ISO-8601 timestamp when the receipt was recorded. |
| `session_id` | Unique session identifier associated with the lease. |
| `agent_id` | Caller-supplied identifier of the agent holding the lease. |
| `backend` | Backend driver name (`headless_browser_cdp`, `virtual_display_container`, or `local_desktop_exclusive`). |
| `fencing_token` | Monotonic fencing token issued for the lease. |
| `action_kind` | Action name executed (or revocation event kind). |
| `latency_ms` | Measured action latency in milliseconds. |
| `abstained` | `True` if the action was explicitly abstained (`abstain=True`), `False` for real executed actions. |
| `kill_switch_checked` | `True` when the global kill-switch gate ran atomically before the operation. |
| `isolation_verified` | `True` when the backend session is isolated without shared physical cursor contention. |
| `revoked` | `True` for durable revocation receipts written when the kill switch revokes an active lease. |
| `error` | Error message/code string on failure or revocation, or `None` on success. |

### Honesty Invariant

Status metrics track `total_actions`, `non_abstained_actions`, and `failed_actions`:

- `non_abstained_actions` only counts **successful** non-abstained actions; failed actions are recorded under `failed_actions` and do not increment `non_abstained_actions`.
- `status()["healthy"]` is **`False`** whenever either condition holds:
  1. `kill_switch_active` is `True`, **OR**
  2. `total_actions > 0` **and** `non_abstained_actions == 0`:
     - `health_reason="all_actions_abstained"` when all recorded actions were abstained.
     - `health_reason="no_successful_actions"` when `total_actions > 0` and `non_abstained_actions == 0` (for example, when non-abstained actions all failed).

Abstained/no-op or failed actions can never satisfy pool health on their own.

## 8. Quick-Start Python API

```python
from fractalpus.cul_pool import (
    BACKEND_HEADLESS_BROWSER_CDP,
    BACKEND_LOCAL_DESKTOP_EXCLUSIVE,
    CulSessionPool,
    ExclusiveLeaseContentionError,
    FencingViolationError,
    KillSwitchTrippedError,
)

with CulSessionPool(
    kill_switch_path=".ops/cul_kill_switch",
    telemetry_path=".ops/cul_pool_telemetry.jsonl",
    default_ttl_sec=30.0,
) as pool:
    # Acquire an isolated headless browser CDP lease (no shared physical cursor)
    lease = pool.acquire(
        agent_id="agent-001",
        preferred_backend=BACKEND_HEADLESS_BROWSER_CDP,
        ttl_sec=30.0,
    )

    # Execute a real (non-abstained) action using the monotonic fencing token
    result = pool.execute_action(
        session_id=lease.session_id,
        fencing_token=lease.fencing_token,
        action_kind="click",
        payload={"x": 120, "y": 240},
        abstain=False,
    )
    assert result.isolation_verified is True
    assert result.kill_switch_checked is True

    # Extend the lease TTL before monotonic expiry
    lease = pool.renew(
        session_id=lease.session_id,
        fencing_token=lease.fencing_token,
        ttl_sec=60.0,
    )

    # Check live health and counters
    snap = pool.status()
    assert snap["healthy"] is True

    # Clean release (subsequent calls with the old token raise FencingViolationError)
    pool.release(session_id=lease.session_id, fencing_token=lease.fencing_token)

    # Exclusive host-desktop acquisition (hard-enforced max_concurrency=1)
    host_lease = pool.acquire(
        agent_id="agent-host",
        preferred_backend=BACKEND_LOCAL_DESKTOP_EXCLUSIVE,
        wait_timeout_sec=0.25,
    )
    pool.release(
        session_id=host_lease.session_id,
        fencing_token=host_lease.fencing_token,
    )

    # Emergency stop: revokes all active leases and writes durable JSONL receipts
    revoked_count = pool.trigger_kill_switch(reason="operator_abort")
    assert pool.status()["healthy"] is False
```

On exiting the `with CulSessionPool(...) as pool:` block, `close()` releases remaining resources so `active_leases == 0`.
