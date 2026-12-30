# S0 Persistent IPC Daemon (`native/s0_ipc_daemon`)

Warm, persistent, stdlib-only JSON-lines IPC daemon serving Fractalpus bus
hot-path operations (`ping`, `health`, `status`, `directory`, `rebind`, `send`,
`hook_eval`, `shutdown`) with zero per-call subprocess spawn overhead.

## Transports
- **Windows (`os.name == "nt"`):** Win32 Named Pipe
  `\\.\pipe\fractalpus-s0-ipc-<hash>` via `ctypes.windll.kernel32`
  using `PIPE_UNLIMITED_INSTANCES = 255`.
- **POSIX (`os.name != "nt"`):** Unix Domain Socket (`AF_UNIX`, `SOCK_STREAM`)
  with `0600` permissions and stale-socket cleanup.

## Security
- Every session generates a fresh 256-bit nonce (`secrets.token_hex(32)`).
- Every request is verified with `hmac.compare_digest` (fail closed on mismatch).
- State file (`<ops_dir>/s0_ipc_daemon.json`) is written atomically.

## Usage
```bash
python -m native.s0_ipc_daemon --repo-root <path> [--ops-dir <path>] [--shifts-dir <path>] [--state-file <path>] [--endpoint <name>]
```

## Protocol Contract
See [protocol.blood](protocol.blood) for the Blood S0 framing, opcode, and
error-code specification.
