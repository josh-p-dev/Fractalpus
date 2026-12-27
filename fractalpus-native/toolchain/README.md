# Blood Toolchain Bootstrap (Zero-Python)

This directory pins the Blood compiler toolchain (`BLOOD_VERSION`, `toolchain.lock.json`, `SHA256SUMS.txt`) and provides zero-Python bootstrap CLIs for Windows and POSIX hosts:

- `bootstrap_blood.ps1` — Windows PowerShell 5.1+ and PowerShell 7+ (zero Python)
- `bootstrap_blood.sh` — POSIX `/bin/sh` for Linux and macOS (zero Python, zero `jq`)
- `test_bootstrap_blood.ps1` — Self-contained zero-Python behavioral verification suite
- `bootstrap_blood.py` — Legacy Python bootstrapper (retained until CI workflows finish migrating)

## Security & Operational Invariants

- **Pinned Lockfile & Dual Checksum Verification:** Cross-verifies every archive's SHA-256 against both `toolchain.lock.json` and `SHA256SUMS.txt` before extraction; unknown/unpinned platforms fail closed.
- **HTTPS-Only Downloads:** Rejects non-`https://` URLs and deletes corrupt temporary downloads immediately on any hash mismatch.
- **Safe Extraction & Atomic Swap:** Rejects ZipSlip (`..`, absolute paths, drive letters) and symlink/device archive entries prior to extraction into a sibling staging directory, validates required layout (`blood[.exe]`, `std-store`, and `--version`), and atomically swaps into the install prefix.
- **Isolated Per-Worker Blood DB:** Validates safe `--worker-slot` / `--isolated-db` identifiers (`^[A-Za-z0-9._-]+$`) to prevent cross-worker DB contention and path traversal.

## Common Usage

### Windows (PowerShell)

```powershell
# Install pinned Blood toolchain into a target directory
powershell -NoProfile -ExecutionPolicy Bypass -File fractalpus-native/toolchain/bootstrap_blood.ps1 install --dest "$env:TEMP\blood-toolchain" --json

# Verify an existing installation without mutating it
powershell -NoProfile -ExecutionPolicy Bypass -File fractalpus-native/toolchain/bootstrap_blood.ps1 --verify-only --dest "$env:TEMP\blood-toolchain" --json

# Print resolved environment variables (including isolated per-worker DB)
powershell -NoProfile -ExecutionPolicy Bypass -File fractalpus-native/toolchain/bootstrap_blood.ps1 --print-env --dest "$env:TEMP\blood-toolchain" --isolated-db worker-1

# Run host + Blood preflight checks
powershell -NoProfile -ExecutionPolicy Bypass -File fractalpus-native/toolchain/bootstrap_blood.ps1 preflight --blood-bin "$env:BLOOD_BIN" --workspace fractalpus-native --json

# Run self-contained zero-Python verification tests
powershell -NoProfile -ExecutionPolicy Bypass -File fractalpus-native/toolchain/test_bootstrap_blood.ps1
```

### Linux / macOS (POSIX `sh`)

```sh
# Install pinned Blood toolchain into a target directory
sh fractalpus-native/toolchain/bootstrap_blood.sh install --dest "${TMPDIR:-/tmp}/blood-toolchain" --json

# Verify an existing installation without mutating it
sh fractalpus-native/toolchain/bootstrap_blood.sh --verify-only --dest "${TMPDIR:-/tmp}/blood-toolchain" --json

# Print resolved environment variables (including isolated per-worker DB)
sh fractalpus-native/toolchain/bootstrap_blood.sh --print-env --dest "${TMPDIR:-/tmp}/blood-toolchain" --isolated-db worker-1

# Run host + Blood preflight checks
sh fractalpus-native/toolchain/bootstrap_blood.sh preflight --blood-bin "$BLOOD_BIN" --workspace fractalpus-native --json
```
