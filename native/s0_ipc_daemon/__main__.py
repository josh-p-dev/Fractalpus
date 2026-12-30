"""CLI entrypoint for ``python -m native.s0_ipc_daemon``."""

from __future__ import annotations

import sys

from native.s0_ipc_daemon.server import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
