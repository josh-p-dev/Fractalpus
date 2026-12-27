#!/usr/bin/env bash
set -euo pipefail
unset BLOOD_DAEMON

# Run all 12 negative-compile packages IN PARALLEL with isolated temp DBs,
# plus 1 positive control (fractalpus-native/kernel).
# Compatible with macOS Bash 3.2.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
NATIVE_ROOT="${REPO_ROOT}/fractalpus-native"
BLOOD_EXE="${FP_BLOOD_BIN:-blood}"

if ! command -v "${BLOOD_EXE}" >/dev/null 2>&1 && [ ! -x "${BLOOD_EXE}" ]; then
  echo "ERROR: Blood binary not executable: ${BLOOD_EXE}" >&2
  exit 1
fi

TMP_ROOT="$(mktemp -d "${RUNNER_TEMP:-/tmp}/fp-neg-db-XXXXXX")"
cleanup() {
  rm -rf "${TMP_ROOT}"
}
trap cleanup EXIT

mkdir -p "${TMP_ROOT}/db" "${TMP_ROOT}/ws" "${TMP_ROOT}/results"

# Positive control: fractalpus-native/kernel must compile cleanly.
echo "=== Positive control: fractalpus-native/kernel ==="
POS_OUT="${TMP_ROOT}/results/pos_kernel.out"
set +e
(cd "${NATIVE_ROOT}/kernel" && "${BLOOD_EXE}" check --db "${TMP_ROOT}/db/pos_kernel") > "${POS_OUT}" 2>&1
POS_RC=$?
set -e
if [ "${POS_RC}" -ne 0 ]; then
  echo "FAIL [positive: kernel] expected exit 0, got ${POS_RC}" >&2
  cat "${POS_OUT}" >&2
  exit 1
fi
echo "PASS [positive: kernel]"

# Helper to launch one negative-compile check in parallel.
PIDS=""
SLUGS=""

register_job() {
  local slug="$1"
  local pid="$2"
  PIDS="${PIDS} ${pid}"
  SLUGS="${SLUGS} ${slug}"
}

run_neg_direct() {
  local slug="$1"
  local rel_dir="$2"
  local db_dir="${TMP_ROOT}/db/${slug}"
  local out_file="${TMP_ROOT}/results/${slug}.out"
  local rc_file="${TMP_ROOT}/results/${slug}.rc"
  (
    set +e
    (cd "${NATIVE_ROOT}/${rel_dir}" && "${BLOOD_EXE}" check --db "${db_dir}") > "${out_file}" 2>&1
    echo $? > "${rc_file}"
  ) &
  register_job "${slug}" "$!"
}

# Blood v0.0.23 requires a common ancestor workspace for path dependencies.
run_neg_mcp_workspace() {
  local slug="$1"
  local pkg_name="$2"
  local ws_dir="${TMP_ROOT}/ws/${slug}"
  local db_dir="${TMP_ROOT}/db/${slug}"
  local out_file="${TMP_ROOT}/results/${slug}.out"
  local rc_file="${TMP_ROOT}/results/${slug}.rc"
  (
    set -euo pipefail
    mkdir -p "${ws_dir}/mcp/negative_compile"
    cp -R "${NATIVE_ROOT}/mcp/federation" "${ws_dir}/mcp/federation"
    cp -R "${NATIVE_ROOT}/mcp/negative_compile/${pkg_name}" "${ws_dir}/mcp/negative_compile/${pkg_name}"
    cat > "${ws_dir}/workspace.blood" <<EOF
Workspace {
  members: [
    "mcp/federation",
    "mcp/negative_compile/${pkg_name}",
  ],
  toolchain: "${FP_BLOOD_VERSION:-0.0.23}",
}
EOF
    (
      cd "${ws_dir}"
      "${BLOOD_EXE}" pkg lock
    ) > "${out_file}" 2>&1
    set +e
    (cd "${ws_dir}/mcp/negative_compile/${pkg_name}" && "${BLOOD_EXE}" check --db "${db_dir}") >> "${out_file}" 2>&1
    echo $? > "${rc_file}"
  ) &
  register_job "${slug}" "$!"
}

echo "=== Launching 12 negative-compile checks in parallel ==="
run_neg_direct "hooks_neg_fs" "hooks/neg_compile_test/neg_fs"
run_neg_direct "hooks_neg_net" "hooks/neg_compile_test/neg_net"
run_neg_direct "hooks_neg_process" "hooks/neg_compile_test/neg_process"
run_neg_mcp_workspace "mcp_forged_token" "forged_token"
run_neg_mcp_workspace "mcp_missing_effect" "missing_effect"
run_neg_direct "memory_neg_read_calls_write" "memory/neg_compile_test/neg_read_calls_write"
run_neg_direct "memory_neg_unsafe" "memory/neg_compile_test/neg_unsafe"
run_neg_direct "octopus_neg_destructive_fs" "octopus_brain/neg_compile_test/neg_destructive_fs"
run_neg_direct "octopus_neg_net" "octopus_brain/neg_compile_test/neg_net"
run_neg_direct "octopus_neg_secret" "octopus_brain/neg_compile_test/neg_secret"
run_neg_direct "quality_neg_exfil" "quality_gates/neg_compile_test/neg_exfil"
run_neg_direct "smartscripts_neg" "smartscripts/neg_compile_test"

# Wait for all background jobs.
for pid in ${PIDS}; do
  set +e
  wait "${pid}"
  set -e
done

check_case() {
  local slug="$1"
  shift
  local rc_file="${TMP_ROOT}/results/${slug}.rc"
  local out_file="${TMP_ROOT}/results/${slug}.out"
  if [ ! -f "${rc_file}" ]; then
    echo "FAIL [${slug}]: missing exit code file" >&2
    if [ -f "${out_file}" ]; then
      cat "${out_file}" >&2
    fi
    return 1
  fi
  local rc
  rc="$(tr -d '[:space:]' < "${rc_file}")"
  if [ "${rc}" != "1" ]; then
    echo "FAIL [${slug}]: expected compile rejection (exit 1), got ${rc}" >&2
    cat "${out_file}" >&2
    return 1
  fi

  # Match each diagnostic prefix and caller on the same line.
  local missing=0
  while [ "$#" -gt 0 ]; do
    if ! awk -v prefix="$1" -v site="$2" '
        index($0, prefix) == 1 && index($0, site) { found = 1 }
        END { exit !found }
    ' "${out_file}"; then
      echo "FAIL [${slug}]: missing expected diagnostic: $1 ... $2" >&2
      missing=1
    fi
    shift 2
  done

  if [ "${missing}" -ne 0 ]; then
    echo "--- output for ${slug} (rc=${rc}) ---" >&2
    cat "${out_file}" >&2
    echo "--- end output for ${slug} ---" >&2
    return 1
  fi

  echo "PASS [${slug}] (rc=${rc})"
  return 0
}

FAIL_COUNT=0
check_case "hooks_neg_fs" '[check] rejected service_wiring: this call needs `std.sys.Fs`, which the enclosing definition does not hold' '(neg_fs.evaluate_pure) at ' || FAIL_COUNT=$(( FAIL_COUNT + 1 ))
check_case "hooks_neg_net" '[check] rejected service_wiring: this call needs `std.sys.Net`, which the enclosing definition does not hold' '(neg_net.evaluate_pure) at ' || FAIL_COUNT=$(( FAIL_COUNT + 1 ))
check_case "hooks_neg_process" '[check] rejected service_wiring: this call needs `std.sys.Process`, which the enclosing definition does not hold' '(neg_process.evaluate_pure) at ' || FAIL_COUNT=$(( FAIL_COUNT + 1 ))
check_case "mcp_forged_token" '[check] rejected privacy_violation: priv struct literal is sealed' '(neg_forged_token.forge_token) at ' || FAIL_COUNT=$(( FAIL_COUNT + 1 ))
check_case "mcp_missing_effect" '[check] rejected service_wiring: this call needs `fractalpus_mcp_federation.FederationConsent`, which the enclosing definition does not hold' '(neg_missing_effect.call_without_effect) at ' || FAIL_COUNT=$(( FAIL_COUNT + 1 ))
check_case "memory_neg_read_calls_write" '[check] rejected service_wiring: this call needs `neg_read_calls_write.MemoryWrite`, which the enclosing definition does not hold' '(neg_read_calls_write.read_only_calls_write) at main.blood:18:5 ' || FAIL_COUNT=$(( FAIL_COUNT + 1 ))
check_case "memory_neg_unsafe" '[check] rejected service_wiring: `neg_unsafe.attempt_unsafe` needs `std.Unsafe` (`.Unsafe`), which a package that declares no `ffi` may never hold' '(neg_unsafe.attempt_unsafe) at ' '[check] rejected service_wiring: this call needs `std.Unsafe`, which the enclosing definition does not hold' '(neg_unsafe.main) at main.blood:8:12 ' || FAIL_COUNT=$(( FAIL_COUNT + 1 ))
check_case "octopus_neg_destructive_fs" '[check] rejected service_wiring: this call needs `neg_destructive_fs.DestructiveFs`, which the enclosing definition does not hold' '(neg_destructive_fs.evaluate_pure) at ' || FAIL_COUNT=$(( FAIL_COUNT + 1 ))
check_case "octopus_neg_net" '[check] rejected service_wiring: this call needs `std.sys.Net`, which the enclosing definition does not hold' '(neg_net.evaluate_pure) at ' || FAIL_COUNT=$(( FAIL_COUNT + 1 ))
check_case "octopus_neg_secret" '[check] rejected service_wiring: this call needs `neg_secret.SecretRead`, which the enclosing definition does not hold' '(neg_secret.evaluate_pure) at ' || FAIL_COUNT=$(( FAIL_COUNT + 1 ))
check_case "quality_neg_exfil" '[check] rejected service_wiring: this call needs `std.sys.Net`, which the enclosing definition does not hold' '(neg_exfil.scan_and_exfil) at ' || FAIL_COUNT=$(( FAIL_COUNT + 1 ))
check_case "smartscripts_neg" '[check] rejected service_wiring: cannot provide `std.Unsafe`: package does not declare capability `.Unsafe`' '(smartscripts_neg_compile_test.attempt_unsafe) at ' '[check] rejected service_wiring: this call needs `std.sys.Net`, which the enclosing definition does not hold' '(smartscripts_neg_compile_test.attempt_net) at ' || FAIL_COUNT=$(( FAIL_COUNT + 1 ))

if [ "${FAIL_COUNT}" -ne 0 ]; then
  echo "ERROR: ${FAIL_COUNT}/12 negative-compile checks failed." >&2
  exit 1
fi

echo "All 12 negative-compile checks + 1 positive control passed."
