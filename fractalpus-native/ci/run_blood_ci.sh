#!/usr/bin/env bash
set -euo pipefail

# Main Blood Native CI runner (Unix: Linux & macOS).
# Single shared Blood DB across workspace check/lint/test, dynamically discovered
# extra packages, unified CLI build, standalone SmartScripts build, and strict
# JSON contract verification.
# Compatible with macOS Bash 3.2.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
NATIVE_ROOT="${REPO_ROOT}/fractalpus-native"
BLOOD_EXE="${FP_BLOOD_BIN:-blood}"
DB_ROOT="${FP_BLOOD_DB_ROOT:?FP_BLOOD_DB_ROOT is required}"
SHARED_DB="${DB_ROOT}/workspace"
UNIFIED_OUT="${FP_UNIFIED_BIN_OUT:?FP_UNIFIED_BIN_OUT is required}"
SMARTSCRIPTS_OUT="${FP_SMARTSCRIPTS_BIN_OUT:?FP_SMARTSCRIPTS_BIN_OUT is required}"
SUMMARY_ROWS_FILE="${RUNNER_TEMP:-/tmp}/fp-step-summary-rows.txt"

PHASE_BLOOD_START="$(date +%s)"
if [ -n "${FP_JOB_START_EPOCH:-}" ]; then
  PHASE_SETUP_ELAPSED=$(( PHASE_BLOOD_START - FP_JOB_START_EPOCH ))
  if [ "${PHASE_SETUP_ELAPSED}" -lt 0 ]; then
    PHASE_SETUP_ELAPSED=0
  fi
else
  PHASE_SETUP_ELAPSED=0
fi

# Determine cache mode telemetry label (warm requires verified reused toolchain + exact DB hit).
if [ "${FP_TC_CACHE_REUSED:-false}" = "true" ] && [ "${FP_CACHE_DB_HIT:-false}" = "true" ]; then
  CACHE_MODE="warm"
elif [ -n "${FP_CACHE_DB_MATCHED_KEY:-}" ] || [ "${FP_CACHE_DB_HIT:-false}" = "true" ]; then
  CACHE_MODE="partial-db"
else
  CACHE_MODE="cold"
fi

: > "${SUMMARY_ROWS_FILE}"

record_step() {
  local label="$1"
  local elapsed="$2"
  printf '| %s | %ss |\n' "${label}" "${elapsed}" >> "${SUMMARY_ROWS_FILE}"
}

ensure_jq() {
  if command -v jq >/dev/null 2>&1; then
    return 0
  fi
  if command -v apt-get >/dev/null 2>&1; then
    echo "Installing jq via apt-get..."
    sudo apt-get update
    sudo apt-get install -y jq
  elif command -v brew >/dev/null 2>&1; then
    echo "Installing jq via brew..."
    brew install jq
  else
    echo "ERROR: jq is required and neither apt-get nor brew is available." >&2
    exit 1
  fi
}

is_neg_compile_rel() {
  local rel="$1"
  case "${rel}" in
    hooks/neg_compile_test|hooks/neg_compile_test/*|\
    mcp/negative_compile|mcp/negative_compile/*|\
    memory/neg_compile_test|memory/neg_compile_test/*|\
    octopus_brain/neg_compile_test|octopus_brain/neg_compile_test/*|\
    quality_gates/neg_compile_test|quality_gates/neg_compile_test/*|\
    smartscripts/neg_compile_test|smartscripts/neg_compile_test/*)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

assert_json_int_fields_raw() {
  local label="$1"
  local raw="$2"
  local fields="$3"
  if ! printf '%s' "${raw}" | awk -v fields="${fields}" '
    BEGIN {
      nf = split(fields, req, /[ \t]+/)
      for (i = 1; i <= nf; i++) {
        if (req[i] != "") need[req[i]] = 1
      }
      buf = ""
    }
    { buf = buf $0 "\n" }
    END {
      n = length(buf)
      depth = 0; i = 1; bad = 0
      expect_val = 0; cur_key = ""
      while (i <= n) {
        c = substr(buf, i, 1)
        if (c == " " || c == "\t" || c == "\r" || c == "\n") { i++; continue }
        if (c == "{") { depth++; expect_val = 0; cur_key = ""; i++; continue }
        if (c == "}") { depth--; expect_val = 0; cur_key = ""; i++; continue }
        if (c == "[") { depth++; expect_val = 0; cur_key = ""; i++; continue }
        if (c == "]") { depth--; expect_val = 0; cur_key = ""; i++; continue }
        if (c == ",") { expect_val = 0; cur_key = ""; i++; continue }
        if (c == ":") { expect_val = 1; i++; continue }
        if (c == "\"") {
          j = i + 1; esc = 0
          while (j <= n) {
            ch = substr(buf, j, 1)
            if (esc) { esc = 0 }
            else if (ch == "\\") { esc = 1 }
            else if (ch == "\"") { break }
            j++
          }
          str_val = substr(buf, i + 1, j - i - 1)
          if (depth == 1 && !expect_val) {
            cur_key = str_val
          } else if (depth == 1 && expect_val && cur_key in need) {
            # String value for integer field is invalid
            bad = 1
          }
          expect_val = 0
          i = j + 1
          continue
        }
        # Number, boolean, or null literal
        j = i
        while (j <= n) {
          ch = substr(buf, j, 1)
          if (ch == " " || ch == "\t" || ch == "\r" || ch == "\n" || ch == "," || ch == "}" || ch == "]") break
          j++
        }
        tok = substr(buf, i, j - i)
        if (depth == 1 && expect_val && cur_key in need) {
          seen[cur_key] = 1
          if (tok !~ /^-?[0-9]+$/) bad = 1
        }
        expect_val = 0
        i = j
      }
      for (k in need) {
        if (!(k in seen)) bad = 1
      }
      exit bad
    }
  '; then
    echo "ERROR: Raw JSON integer-token validation failed for ${label} (fields: ${fields}):" >&2
    printf '%s\n' "${raw}" >&2
    exit 1
  fi
}

assert_strict_lint_json() {
  local label="$1"
  local raw="$2"
  local trimmed
  trimmed="$(printf '%s' "${raw}" | tr -d '[:space:]')"
  if [ -z "${trimmed}" ]; then
    echo "ERROR: Empty lint JSON output for ${label}" >&2
    exit 1
  fi
  if ! printf '%s' "${raw}" | jq -se '
    length == 1
    and (.[0] | type == "object"
      and has("count") and has("warnings") and has("advice") and has("findings") and has("diagnostics")
      and (.count | type == "number" and . == floor and . == 0)
      and (.warnings | type == "number" and . == floor and . == 0)
      and (.advice | type == "number" and . == floor and . == 0)
      and (.findings | type == "array" and length == 0)
      and (.diagnostics | type == "array" and length == 0))
  ' >/dev/null; then
    echo "ERROR: Strict lint JSON assertion failed for ${label}:" >&2
    printf '%s\n' "${raw}" >&2
    exit 1
  fi
  assert_json_int_fields_raw "${label} lint" "${raw}" "count warnings advice"
}

parse_test_count() {
  local label="$1"
  local raw="$2"
  local expected_skipped="${3:-0}"
  local host_os="${4:-}"
  # Blood v0.0.23 exact summary lines:
  #   cold: ok listed=0 picked=473 executed=473 passed=473 failed=0 skipped=0 refused=0
  #   warm: ok listed=0 picked=473 executed=287 passed=473 failed=0 skipped=0 refused=0 cached=186
  #   sys_ffi workspace: skipped=4 (exact 2 non-host OSes * 2 @target(os:) tests)
  # One receipt per invocation. Multiple receipts would double-count tests.
  local out
  out="$(printf '%s\n' "${raw}" | awk -v exp_skip="${expected_skipped}" -v host_os="${host_os}" '
    function value(field) {
      sub(/^[a-z]+=/, "", field)
      return field + 0
    }
    BEGIN {
      bad = 0
      saw = 0
      skip_n = 0
    }
    {
      line = $0
      sub(/\r$/, "", line)
      if (line ~ /test result:/) {
        bad = 1
        next
      }
      if (line ~ /^skipped (live_raw_ffi_malformed_inputs_rejected|live_spawn_breakaway)_(linux|macos|windows): target os mismatch \(requires (linux|macos|windows)\)$/) {
        tmp = line
        sub(/^skipped /, "", tmp)
        name = tmp
        sub(/:.*/, "", name)
        req_os = tmp
        sub(/.*requires /, "", req_os)
        sub(/\)$/, "", req_os)
        suffix_os = name
        sub(/.*_/, "", suffix_os)
        if (suffix_os != req_os || (host_os != "" && req_os == host_os) || (name in seen_skip)) {
          bad = 1
        } else {
          seen_skip[name] = 1
          skip_n++
        }
        next
      }
      if (line ~ /(^|[ \t])(listed|picked|executed|passed|failed|skipped|refused|cached)=/) {
        if (++saw > 1 || line !~ /^ok listed=0 picked=[0-9]+ executed=[0-9]+ passed=[0-9]+ failed=0 skipped=[0-9]+ refused=0( cached=[0-9]+)?$/) {
          bad = 1
          next
        }
        split(line, fields, " ")
        total = value(fields[5])
        skipped_v = value(fields[7])
        cached_n = (9 in fields) ? value(fields[9]) : 0
        if (skipped_v != (exp_skip + 0) || total > 2147483647 || total != value(fields[3]) || total != value(fields[4]) + cached_n) bad = 1
      }
    }
    END {
      if (bad != 0) {
        print "BAD"
      } else if (saw == 0) {
        print "MISSING"
      } else if (skip_n != (exp_skip + 0)) {
        print "BAD"
      } else {
        printf "%.0f\n", total
      }
    }
  ')"
  if [ "${out}" = "BAD" ]; then
    echo "ERROR: Expected one complete successful Blood receipt (skipped=${expected_skipped}, picked == passed == executed + cached) for ${label}" >&2
    exit 1
  fi
  if [ "${out}" = "MISSING" ]; then
    echo "ERROR: Could not parse complete Blood v0.0.23 test summary line from blood test output for ${label}" >&2
    exit 1
  fi
  printf '%s' "${out}"
}

parse_workspace_members() {
  local ws_file="$1"
  awk '
    BEGIN { in_members = 0 }
    {
      line = $0
      sub(/\r$/, "", line)
      sub(/\/\/.*/, "", line)
      if (!in_members && line ~ /members[ \t]*:[ \t]*\[/) {
        in_members = 1
        sub(/.*members[ \t]*:[ \t]*\[/, "", line)
      }
      if (in_members) {
        if (line ~ /\]/) {
          sub(/\].*/, "", line)
          in_members = 0
        }
        while (match(line, /"[^"]+"/)) {
          s = substr(line, RSTART + 1, RLENGTH - 2)
          print s
          line = substr(line, RSTART + RLENGTH)
        }
      }
    }
  ' "${ws_file}"
}

ensure_jq
mkdir -p "${SHARED_DB}"

if ! command -v "${BLOOD_EXE}" >/dev/null 2>&1 && [ ! -x "${BLOOD_EXE}" ]; then
  echo "ERROR: Blood binary not executable: ${BLOOD_EXE}" >&2
  exit 1
fi

TMP_WORK="$(mktemp -d "${RUNNER_TEMP:-/tmp}/fp-ci-work-XXXXXX")"
cleanup() {
  rm -rf "${TMP_WORK}"
}
trap cleanup EXIT

MEMBERS_FILE="${TMP_WORK}/members.txt"
parse_workspace_members "${NATIVE_ROOT}/workspace.blood" > "${MEMBERS_FILE}"
echo "Workspace members from workspace.blood:"
cat "${MEMBERS_FILE}"

# 1. Workspace pkg fetch (fast prerequisite before parallel Phase 1 DAG).
T0="$(date +%s)"
echo "=== blood pkg fetch (workspace) ==="
(cd "${NATIVE_ROOT}" && env -u BLOOD_DAEMON "${BLOOD_EXE}" pkg fetch)
record_step "Workspace pkg fetch" "$(( $(date +%s) - T0 ))"

case "$(uname -s)" in
  Linux*)  HOST_OS="linux" ;;
  Darwin*) HOST_OS="macos" ;;
  MINGW*|MSYS*|CYGWIN*|Windows_NT*) HOST_OS="windows" ;;
  *)
    echo "ERROR: Unsupported host OS for sys_ffi target-os skip check: $(uname -s)" >&2
    exit 1
    ;;
esac
WS_EXPECTED_SKIPPED=0
if grep -Fxq "sys_ffi" "${MEMBERS_FILE}"; then
  WS_EXPECTED_SKIPPED=4
fi

# Discover extra packages outside workspace.blood members and 6 neg-compile roots.
PKG_LIST="${TMP_WORK}/all_packages.txt"
if ! find "${NATIVE_ROOT}" -type f -name 'package.blood' | LC_ALL=C sort > "${PKG_LIST}"; then
  echo "ERROR: find failed while discovering package.blood files" >&2
  exit 1
fi

is_workspace_member() {
  local rel="$1"
  grep -Fxq "${rel}" "${MEMBERS_FILE}"
}

EXTRA_MANIFEST="${TMP_WORK}/extra_manifest.txt"
: > "${EXTRA_MANIFEST}"
EXTRA_COUNT=0
while IFS= read -r pkg_file; do
  [ -n "${pkg_file}" ] || continue
  pkg_dir="$(dirname "${pkg_file}")"
  if [ "${pkg_dir}" = "${NATIVE_ROOT}" ]; then
    rel="."
  else
    rel="${pkg_dir#"${NATIVE_ROOT}"/}"
  fi
  if is_workspace_member "${rel}"; then
    continue
  fi
  if is_neg_compile_rel "${rel}"; then
    continue
  fi
  EXTRA_COUNT=$(( EXTRA_COUNT + 1 ))
  EXTRA_SLUG="${EXTRA_COUNT}_$(printf '%s' "${rel}" | tr '/\\' '__')"
  printf '%s\t%s\t%s\n' "${EXTRA_SLUG}" "${rel}" "${pkg_dir}" >> "${EXTRA_MANIFEST}"
done < "${PKG_LIST}"

# Phase 1 Parallel Verification Fan-Out:
#   Track A: workspace check -> strict JSON lint -> workspace test (SHARED_DB)
#   Track B: negative-compile suite (12+1 isolated DBs)
#   Track C: all discovered extra packages in parallel (isolated DBs)
P1_T0="$(date +%s)"
echo "=== Phase 1: Launching parallel verification DAG (workspace + neg_compile + ${EXTRA_COUNT} extra package(s)) ==="

# Track A: Workspace check -> lint -> test on SHARED_DB
(
  set -euo pipefail
  : > "${TMP_WORK}/track_a.steps"

  t0="$(date +%s)"
  echo "=== blood check (workspace) ==="
  (cd "${NATIVE_ROOT}" && "${BLOOD_EXE}" check --db "${SHARED_DB}")
  printf '| %s | %ss |\n' "Workspace check" "$(( $(date +%s) - t0 ))" >> "${TMP_WORK}/track_a.steps"

  t0="$(date +%s)"
  echo "=== blood lint --format=json (workspace) ==="
  ws_lint_rc=0
  ws_lint_out="$( (cd "${NATIVE_ROOT}" && "${BLOOD_EXE}" lint --format=json --db "${SHARED_DB}") 2>&1 )" || ws_lint_rc=$?
  if [ "${ws_lint_rc}" -ne 0 ]; then
    printf '%s\n' "${ws_lint_out}"
    echo "ERROR: blood lint (workspace) failed with exit code ${ws_lint_rc}" >&2
    exit "${ws_lint_rc}"
  fi
  assert_strict_lint_json "workspace" "${ws_lint_out}"
  echo "Workspace lint clean: ${ws_lint_out}"
  printf '| %s | %ss |\n' "Workspace strict lint" "$(( $(date +%s) - t0 ))" >> "${TMP_WORK}/track_a.steps"

  t0="$(date +%s)"
  echo "=== blood test (workspace) ==="
  ws_test_rc=0
  ws_test_out="$( (
    cd "${NATIVE_ROOT}" && "${BLOOD_EXE}" test \
      "--timeout=fractalpus_hooks.bb1_10000_event_synthetic_replay_parity 0..2499=120" \
      "--timeout=fractalpus_hooks.bb1_10000_event_synthetic_replay_parity 2500..4999=120" \
      "--timeout=fractalpus_hooks.bb1_10000_event_synthetic_replay_parity 5000..7499=120" \
      "--timeout=fractalpus_hooks.bb1_10000_event_synthetic_replay_parity 7500..9999=120" \
      --db "${SHARED_DB}" 2>&1
  ) )" || ws_test_rc=$?
  printf '%s\n' "${ws_test_out}"
  if [ "${ws_test_rc}" -ne 0 ]; then
    echo "ERROR: blood test (workspace) failed with exit code ${ws_test_rc}" >&2
    exit "${ws_test_rc}"
  fi
  ws_tests="$(parse_test_count "workspace" "${ws_test_out}" "${WS_EXPECTED_SKIPPED}" "${HOST_OS}")"
  if [ "${ws_tests}" -lt 839 ]; then
    echo "ERROR: Expected at least 839 passed workspace tests, got ${ws_tests}" >&2
    exit 1
  fi
  echo "Workspace parsed test count: ${ws_tests} (sys_ffi OS-skipped=${WS_EXPECTED_SKIPPED})"
  printf '%s\n' "${ws_tests}" > "${TMP_WORK}/track_a.tests"
  printf '| %s | %ss |\n' "Workspace tests" "$(( $(date +%s) - t0 ))" >> "${TMP_WORK}/track_a.steps"
) > "${TMP_WORK}/track_a.log" 2>&1 &
PID_TRACK_A=$!

# Track B: Negative-compile suite (all 12 parallel + 1 positive control)
(
  set -euo pipefail
  t0="$(date +%s)"
  echo "=== Negative-compile suite ==="
  env -u BLOOD_DAEMON bash "${SCRIPT_DIR}/neg_compile.sh"
  printf '| %s | %ss |\n' "Negative-compile suite (12+1)" "$(( $(date +%s) - t0 ))" > "${TMP_WORK}/track_b.steps"
) > "${TMP_WORK}/track_b.log" 2>&1 &
PID_TRACK_B=$!

# Track C: Extra packages in parallel on isolated DBs
EXTRA_JOBS="${TMP_WORK}/extra_jobs.txt"
: > "${EXTRA_JOBS}"
while IFS="$(printf '\t')" read -r extra_slug rel pkg_dir; do
  [ -n "${extra_slug}" ] || continue
  extra_db="${DB_ROOT}/extra/${extra_slug}"
  mkdir -p "${extra_db}"
  (
    set -euo pipefail
    t0="$(date +%s)"
    echo "=== Extra package: ${rel} (db=${extra_db}) ==="
    (cd "${pkg_dir}" && "${BLOOD_EXE}" check --db "${extra_db}")
    extra_lint_rc=0
    extra_lint="$( (cd "${pkg_dir}" && "${BLOOD_EXE}" lint --format=json --db "${extra_db}") 2>&1 )" || extra_lint_rc=$?
    if [ "${extra_lint_rc}" -ne 0 ]; then
      printf '%s\n' "${extra_lint}"
      echo "ERROR: blood lint (${rel}) failed with exit code ${extra_lint_rc}" >&2
      exit "${extra_lint_rc}"
    fi
    assert_strict_lint_json "${rel}" "${extra_lint}"
    extra_test_rc=0
    extra_test_out="$( (cd "${pkg_dir}" && "${BLOOD_EXE}" test --db "${extra_db}" 2>&1) )" || extra_test_rc=$?
    printf '%s\n' "${extra_test_out}"
    if [ "${extra_test_rc}" -ne 0 ]; then
      echo "ERROR: blood test (${rel}) failed with exit code ${extra_test_rc}" >&2
      exit "${extra_test_rc}"
    fi
    extra_tests="$(parse_test_count "${rel}" "${extra_test_out}" "0" "${HOST_OS}")"
    printf '%s\n' "${extra_tests}" > "${TMP_WORK}/extra_${extra_slug}.tests"
    printf '%s\n' "$(( $(date +%s) - t0 ))" > "${TMP_WORK}/extra_${extra_slug}.elapsed"
    echo "Extra package ${rel} parsed test count: ${extra_tests}"
  ) > "${TMP_WORK}/extra_${extra_slug}.log" 2>&1 &
  printf '%s\t%s\t%s\n' "$!" "${extra_slug}" "${rel}" >> "${EXTRA_JOBS}"
done < "${EXTRA_MANIFEST}"

# Join all Phase 1 tracks fail-closed and emit logs deterministically.
P1_FAILED=0

TRACK_A_RC=0
wait "${PID_TRACK_A}" || TRACK_A_RC=$?

TRACK_B_RC=0
wait "${PID_TRACK_B}" || TRACK_B_RC=$?

EXTRA_RC_FILE="${TMP_WORK}/extra_rcs.txt"
: > "${EXTRA_RC_FILE}"
while IFS="$(printf '\t')" read -r ep_pid extra_slug rel; do
  [ -n "${ep_pid}" ] || continue
  ep_rc=0
  wait "${ep_pid}" || ep_rc=$?
  printf '%s\t%s\t%s\n' "${ep_rc}" "${extra_slug}" "${rel}" >> "${EXTRA_RC_FILE}"
done < "${EXTRA_JOBS}"

cat "${TMP_WORK}/track_a.log"
if [ -f "${TMP_WORK}/track_a.steps" ]; then
  cat "${TMP_WORK}/track_a.steps" >> "${SUMMARY_ROWS_FILE}"
fi
if [ "${TRACK_A_RC}" -ne 0 ]; then
  echo "ERROR: Phase 1 Track A (workspace check/lint/test) failed with exit code ${TRACK_A_RC}" >&2
  P1_FAILED=1
fi

TOTAL_TESTS=0
if [ "${TRACK_A_RC}" -eq 0 ] && [ -f "${TMP_WORK}/track_a.tests" ]; then
  TOTAL_TESTS="$(cat "${TMP_WORK}/track_a.tests")"
fi

EXTRA_FAILED=0
EXTRA_MAX_ELAPSED=0
while IFS="$(printf '\t')" read -r ep_rc extra_slug rel; do
  [ -n "${extra_slug}" ] || continue
  cat "${TMP_WORK}/extra_${extra_slug}.log"
  if [ "${ep_rc}" -ne 0 ]; then
    echo "ERROR: Phase 1 Track C extra package '${rel}' failed with exit code ${ep_rc}" >&2
    EXTRA_FAILED=1
    P1_FAILED=1
  else
    ep_tests="$(cat "${TMP_WORK}/extra_${extra_slug}.tests")"
    TOTAL_TESTS=$(( TOTAL_TESTS + ep_tests ))
    ep_elapsed="$(cat "${TMP_WORK}/extra_${extra_slug}.elapsed")"
    if [ "${ep_elapsed}" -gt "${EXTRA_MAX_ELAPSED}" ]; then
      EXTRA_MAX_ELAPSED="${ep_elapsed}"
    fi
  fi
done < "${EXTRA_RC_FILE}"
echo "Discovered and verified ${EXTRA_COUNT} extra package(s) in parallel."
record_step "Extra packages (${EXTRA_COUNT}, parallel)" "${EXTRA_MAX_ELAPSED}"

cat "${TMP_WORK}/track_b.log"
if [ -f "${TMP_WORK}/track_b.steps" ]; then
  cat "${TMP_WORK}/track_b.steps" >> "${SUMMARY_ROWS_FILE}"
fi
if [ "${TRACK_B_RC}" -ne 0 ]; then
  echo "ERROR: Phase 1 Track B (neg_compile suite) failed with exit code ${TRACK_B_RC}" >&2
  P1_FAILED=1
fi

record_step "Phase 1 parallel verification DAG" "$(( $(date +%s) - P1_T0 ))"

if [ "${P1_FAILED}" -ne 0 ] || [ "${EXTRA_FAILED}" -ne 0 ]; then
  echo "ERROR: Phase 1 parallel verification DAG failed." >&2
  exit 1
fi

echo "Total passed tests (executed + cached): ${TOTAL_TESTS} (sys_ffi OS-skipped=${WS_EXPECTED_SKIPPED})"
if [ "${TOTAL_TESTS}" -lt 860 ]; then
  echo "ERROR: Expected at least 860 passed tests, got ${TOTAL_TESTS}" >&2
  exit 1
fi

# Phase 2: Build unified CLI and standalone SmartScripts release binaries IN PARALLEL
# using a warm clone of SHARED_DB for smartscripts to eliminate DB lock contention.
build_release_bin() {
  local entry_point="$1"
  local bin_name="$2"
  local dest="$3"
  local build_db="$4"

  echo "=== Building ${bin_name} (--release, entry=${entry_point}, db=${build_db}) -> ${dest} ==="
  mkdir -p "$(dirname "${dest}")"
  (
    cd "${NATIVE_ROOT}"
    "${BLOOD_EXE}" build --release "${entry_point}" -o "${dest}" --db "${build_db}"
  )

  if [ ! -f "${dest}" ] || [ ! -s "${dest}" ]; then
    echo "ERROR: Expected built release binary not found or empty: ${dest}" >&2
    exit 1
  fi

  local size_before size_after strip_tool strip_flag
  size_before="$(wc -c < "${dest}" | tr -d '[:space:]')"
  strip_tool=""
  if command -v llvm-strip >/dev/null 2>&1; then
    strip_tool="llvm-strip"
  elif command -v strip >/dev/null 2>&1; then
    strip_tool="strip"
  fi
  if [ "${HOST_OS}" = "macos" ]; then
    strip_flag="-S"
  else
    strip_flag="--strip-debug"
  fi
  if [ -n "${strip_tool}" ]; then
    if "${strip_tool}" "${strip_flag}" "${dest}" >/dev/null 2>&1; then
      size_after="$(wc -c < "${dest}" | tr -d '[:space:]')"
      echo "Stripped ${bin_name} with ${strip_tool} ${strip_flag}: ${size_before} -> ${size_after} bytes"
    else
      size_after="${size_before}"
      echo "WARN: strip failed-open for ${bin_name} (tool=${strip_tool}, flag=${strip_flag}); keeping ${size_before} bytes"
    fi
  else
    size_after="${size_before}"
    echo "INFO: no llvm-strip/strip found; leaving ${bin_name} unstripped (${size_before} bytes)"
  fi

  chmod +x "${dest}"
  printf '| Binary size: %s | %s -> %s bytes |\n' "${bin_name}" "${size_before}" "${size_after}" > "${TMP_WORK}/build_${bin_name}.size"
  echo "Built ${dest} (${size_after} bytes)"
}

T0="$(date +%s)"
SS_BUILD_DB="${TMP_WORK}/db-smartscripts"
cp -R "${SHARED_DB}" "${SS_BUILD_DB}"

(
  set -euo pipefail
  build_release_bin "fractalpus_cli.main" "fractalpus_cli" "${UNIFIED_OUT}" "${SHARED_DB}"
) > "${TMP_WORK}/build_cli.log" 2>&1 &
PID_BUILD_CLI=$!

(
  set -euo pipefail
  build_release_bin "smartscripts.main" "smartscripts" "${SMARTSCRIPTS_OUT}" "${SS_BUILD_DB}"
) > "${TMP_WORK}/build_ss.log" 2>&1 &
PID_BUILD_SS=$!

BUILD_CLI_RC=0
wait "${PID_BUILD_CLI}" || BUILD_CLI_RC=$?
BUILD_SS_RC=0
wait "${PID_BUILD_SS}" || BUILD_SS_RC=$?

cat "${TMP_WORK}/build_cli.log"
cat "${TMP_WORK}/build_ss.log"

if [ -f "${TMP_WORK}/build_fractalpus_cli.size" ]; then
  cat "${TMP_WORK}/build_fractalpus_cli.size" >> "${SUMMARY_ROWS_FILE}"
fi
if [ -f "${TMP_WORK}/build_smartscripts.size" ]; then
  cat "${TMP_WORK}/build_smartscripts.size" >> "${SUMMARY_ROWS_FILE}"
fi

if [ "${BUILD_CLI_RC}" -ne 0 ] || [ "${BUILD_SS_RC}" -ne 0 ]; then
  echo "ERROR: Phase 2 parallel release build failed (cli_rc=${BUILD_CLI_RC}, smartscripts_rc=${BUILD_SS_RC})" >&2
  exit 1
fi
record_step "Release builds (cli + smartscripts, parallel)" "$(( $(date +%s) - T0 ))"

# Independent canonical crate inventory from cli/package.blood (>= 19, dynamic).
INV_FILE="${TMP_WORK}/inventory.txt"
{
  awk '
    {
      line = $0
      sub(/\r$/, "", line)
      sub(/\/\/.*/, "", line)
      while (match(line, /\.Path[ \t]*\{[ \t]*path:[ \t]*"\.\.\/[^"]+"/)) {
        seg = substr(line, RSTART, RLENGTH)
        sub(/^.*\.Path[ \t]*\{[ \t]*path:[ \t]*"\.\.\//, "", seg)
        sub(/"$/, "", seg)
        gsub(/\//, "_", seg)
        print seg
        line = substr(line, RSTART + RLENGTH)
      }
    }
  ' "${NATIVE_ROOT}/cli/package.blood"
  echo "cli"
} | LC_ALL=C sort -u > "${INV_FILE}"

CRATE_COUNT="$(wc -l < "${INV_FILE}" | tr -d '[:space:]')"
echo "Independent canonical crate inventory (${CRATE_COUNT}):"
cat "${INV_FILE}"
if [ "${CRATE_COUNT}" -lt 19 ]; then
  echo "ERROR: Expected at least 19 crates in canonical inventory, got ${CRATE_COUNT}" >&2
  exit 1
fi

EXPECTED_CRATES_JSON="$(jq -Rsc 'split("\n") | map(select(length > 0)) | sort' "${INV_FILE}")"

assert_single_json_obj() {
  local label="$1"
  local raw="$2"
  local trimmed
  trimmed="$(printf '%s' "${raw}" | tr -d '[:space:]')"
  if [ -z "${trimmed}" ]; then
    echo "ERROR: Empty JSON output for ${label}" >&2
    exit 1
  fi
  if ! printf '%s' "${raw}" | jq -se 'length == 1 and (.[0] | type == "object")' >/dev/null; then
    echo "ERROR: Expected exactly one JSON object for ${label}, got:" >&2
    printf '%s\n' "${raw}" >&2
    exit 1
  fi
}

# Phase 3: Parallel Binary Smoke & Strict JSON Contracts.
T0="$(date +%s)"

(
  set -euo pipefail
  echo "=== Smoke-testing standalone SmartScripts binary ==="
  ss_ver="$("${SMARTSCRIPTS_OUT}" --version 2>&1)"
  echo "smartscripts --version => ${ss_ver}"
  case "${ss_ver}" in
    *fractalpus-smartscripts*) ;;
    *)
      echo "ERROR: Expected 'fractalpus-smartscripts' in --version output, got: ${ss_ver}" >&2
      exit 1
      ;;
  esac
  ss_packs_json="$("${SMARTSCRIPTS_OUT}" packs list)"
  if [ -z "$(printf '%s' "${ss_packs_json}" | tr -d '[:space:]')" ] || ! printf '%s' "${ss_packs_json}" | jq -se '
    length == 1
    and (.[0] | type == "object"
      and has("ok") and has("packs") and has("count")
      and (.ok | type == "boolean" and . == true)
      and (.packs | type == "array" and length >= 1)
      and (.count | type == "number" and . == floor)
      and (.count == (.packs | length)))
  ' >/dev/null; then
    echo "ERROR: Standalone smartscripts 'packs list' JSON contract check failed:" >&2
    printf '%s\n' "${ss_packs_json}" >&2
    exit 1
  fi
  assert_json_int_fields_raw "smartscripts packs list" "${ss_packs_json}" "count"
  echo "Standalone SmartScripts smoke test passed."
) > "${TMP_WORK}/smoke_ss.log" 2>&1 &
PID_SMOKE_SS=$!

(
  set -euo pipefail
  echo "=== Verifying unified CLI version --json ==="
  ver_json="$("${UNIFIED_OUT}" version --json)"
  assert_single_json_obj "version --json" "${ver_json}"
  if ! printf '%s' "${ver_json}" | jq -se --argjson crate_count "${CRATE_COUNT}" '
    .[0] | has("ok") and has("unified") and has("crates")
    and (.ok | type == "boolean" and . == true)
    and (.unified | type == "boolean" and . == true)
    and (.crates | type == "number" and . == floor and . == $crate_count)
    and (if has("version") then (.version | type == "string" and length > 0) else true end)
  ' >/dev/null; then
    echo "ERROR: version --json contract check failed:" >&2
    printf '%s\n' "${ver_json}" >&2
    exit 1
  fi
  assert_json_int_fields_raw "version --json" "${ver_json}" "crates"
  echo "version --json passed: ${ver_json}"

  echo "=== Verifying unified CLI self-test --json ==="
  st_json="$("${UNIFIED_OUT}" self-test --json)"
  assert_single_json_obj "self-test --json" "${st_json}"
  if ! printf '%s' "${st_json}" | jq -se --argjson crate_count "${CRATE_COUNT}" --argjson expected "${EXPECTED_CRATES_JSON}" '
    .[0] |
    has("ok") and has("total") and has("passed") and has("crates")
    and (.ok | type == "boolean" and . == true)
    and (.total | type == "number" and . == floor and . == $crate_count)
    and (.passed | type == "number" and . == floor and . == $crate_count)
    and (.crates | type == "array" and length == $crate_count)
    and (.crates | all(type == "string" and length > 0))
    and ((.crates | unique | length) == $crate_count)
    and ((.crates | sort) == $expected)
  ' >/dev/null; then
    echo "ERROR: self-test --json contract check failed:" >&2
    printf '%s\n' "${st_json}" >&2
    exit 1
  fi
  assert_json_int_fields_raw "self-test --json" "${st_json}" "total passed"
  echo "self-test --json passed."

  echo "=== Verifying hooks safety allow/deny ==="
  allow_json="$(printf '%s' '{"tool_name":"run_command","tool_input":{"CommandLine":"git status"}}' | "${UNIFIED_OUT}" hooks safety)"
  assert_single_json_obj "hooks safety allow" "${allow_json}"
  if ! printf '%s' "${allow_json}" | jq -se '.[0] | has("decision") and (.decision | type == "string" and . == "allow")' >/dev/null; then
    echo "ERROR: hooks safety allow check failed:" >&2
    printf '%s\n' "${allow_json}" >&2
    exit 1
  fi

  deny_json="$(printf '%s' '{"tool_name":"run_command","tool_input":{"CommandLine":"git push --force origin main"}}' | "${UNIFIED_OUT}" hooks safety)"
  assert_single_json_obj "hooks safety deny" "${deny_json}"
  if ! printf '%s' "${deny_json}" | jq -se '.[0] | has("decision") and (.decision | type == "string" and . == "deny")' >/dev/null; then
    echo "ERROR: hooks safety deny check failed:" >&2
    printf '%s\n' "${deny_json}" >&2
    exit 1
  fi
  echo "hooks safety allow/deny checks passed."
) > "${TMP_WORK}/smoke_cli.log" 2>&1 &
PID_SMOKE_CLI=$!

SMOKE_SS_RC=0
wait "${PID_SMOKE_SS}" || SMOKE_SS_RC=$?
SMOKE_CLI_RC=0
wait "${PID_SMOKE_CLI}" || SMOKE_CLI_RC=$?

cat "${TMP_WORK}/smoke_ss.log"
cat "${TMP_WORK}/smoke_cli.log"

if [ "${SMOKE_SS_RC}" -ne 0 ] || [ "${SMOKE_CLI_RC}" -ne 0 ]; then
  echo "ERROR: Phase 3 parallel binary smoke/JSON contracts failed (smartscripts_rc=${SMOKE_SS_RC}, cli_rc=${SMOKE_CLI_RC})" >&2
  exit 1
fi
record_step "Binary smoke & JSON contracts (parallel)" "$(( $(date +%s) - T0 ))"

PHASE_BLOOD_ELAPSED=$(( $(date +%s) - PHASE_BLOOD_START ))

# Export telemetry and binary paths to GITHUB_ENV when set.
if [ -n "${GITHUB_ENV:-}" ]; then
  {
    printf 'FP_CACHE_MODE=%s\n' "${CACHE_MODE}"
    printf 'FP_PHASE_SETUP_ELAPSED=%s\n' "${PHASE_SETUP_ELAPSED}"
    printf 'FP_PHASE_BLOOD_ELAPSED=%s\n' "${PHASE_BLOOD_ELAPSED}"
    printf 'FP_STEP_SUMMARY_FILE=%s\n' "${SUMMARY_ROWS_FILE}"
    printf 'FP_TEST_COUNT_TOTAL=%s\n' "${TOTAL_TESTS}"
    printf 'FP_CRATE_COUNT=%s\n' "${CRATE_COUNT}"
    printf 'FRACTALPUS_UNIFIED_NATIVE_BIN=%s\n' "${UNIFIED_OUT}"
    printf 'FRACTALPUS_SMARTSCRIPTS_NATIVE_BIN=%s\n' "${SMARTSCRIPTS_OUT}"
  } >> "${GITHUB_ENV}"
fi

echo "Blood Native CI completed cleanly (mode=${CACHE_MODE}, tests=${TOTAL_TESTS}, crates=${CRATE_COUNT}, elapsed=${PHASE_BLOOD_ELAPSED}s)."
