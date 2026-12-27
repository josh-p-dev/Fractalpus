#!/usr/bin/env bash
set -euo pipefail

# Clean teardown for the shared Blood build DB and daemon.
# Fails closed on unexpected daemon/cache errors (no `|| true`).
# Compatible with macOS Bash 3.2.

BLOOD_EXE="${FP_BLOOD_BIN:-blood}"
DB_ROOT="${FP_BLOOD_DB_ROOT:?FP_BLOOD_DB_ROOT is required}"
SHARED_DB="${DB_ROOT}/workspace"

if ! command -v "${BLOOD_EXE}" >/dev/null 2>&1 && [ ! -x "${BLOOD_EXE}" ]; then
  echo "ERROR: Blood binary not executable: ${BLOOD_EXE}" >&2
  exit 1
fi

is_no_daemon_msg() {
  local lower
  lower="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
  case "${lower}" in
    *"not running"*|*"no daemon"*)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

echo "Checking Blood daemon status for DB: ${SHARED_DB}"
set +e
STATUS_OUT="$(env -u LD_LIBRARY_PATH -u DYLD_LIBRARY_PATH -u DYLD_FALLBACK_LIBRARY_PATH -u DYLD_INSERT_LIBRARIES "${BLOOD_EXE}" daemon status --db "${SHARED_DB}" 2>&1)"
STATUS_RC=$?
set -e

if [ "${STATUS_RC}" -eq 0 ]; then
  echo "Daemon status: ${STATUS_OUT}"
  if is_no_daemon_msg "${STATUS_OUT}"; then
    echo "No active Blood daemon reported."
  else
    echo "Stopping active Blood daemon..."
    set +e
    STOP_OUT="$(env -u LD_LIBRARY_PATH -u DYLD_LIBRARY_PATH -u DYLD_FALLBACK_LIBRARY_PATH -u DYLD_INSERT_LIBRARIES "${BLOOD_EXE}" daemon stop --db "${SHARED_DB}" 2>&1)"
    STOP_RC=$?
    set -e
    echo "Daemon stop output: ${STOP_OUT}"
    if [ "${STOP_RC}" -ne 0 ]; then
      if is_no_daemon_msg "${STOP_OUT}"; then
        echo "Daemon exited before stop completed (no active daemon)."
      else
        echo "ERROR: blood daemon stop failed (rc=${STOP_RC}): ${STOP_OUT}" >&2
        exit "${STOP_RC}"
      fi
    fi
  fi
else
  if is_no_daemon_msg "${STATUS_OUT}"; then
    echo "No active Blood daemon (${STATUS_OUT})."
  else
    echo "ERROR: blood daemon status failed unexpectedly (rc=${STATUS_RC}): ${STATUS_OUT}" >&2
    exit "${STATUS_RC}"
  fi
fi

echo "Pruning Blood cache for DB: ${SHARED_DB}"
"${BLOOD_EXE}" cache prune --db "${SHARED_DB}"
echo "Teardown completed cleanly."
