"""Fractalpus S0 persistent IPC daemon (stdlib-only, cross-platform)."""

from native.s0_ipc_daemon.server import (
    DEFAULT_STATE_FILENAME,
    PIPE_UNLIMITED_INSTANCES,
    S0IpcDaemon,
    default_endpoint,
    evaluate_hook,
    main,
)

__all__ = [
    "DEFAULT_STATE_FILENAME",
    "PIPE_UNLIMITED_INSTANCES",
    "S0IpcDaemon",
    "default_endpoint",
    "evaluate_hook",
    "main",
]
