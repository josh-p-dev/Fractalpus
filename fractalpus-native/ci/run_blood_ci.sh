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

# 1. Workspace pkg fetch, check, strict JSON lint, and test on shared DB.
T0="$(date +%s)"
echo "=== blood pkg fetch (workspace) ==="
(cd "${NATIVE_ROOT}" && env -u BLOOD_DAEMON "${BLOOD_EXE}" pkg fetch)
record_step "Workspace pkg fetch" "$(( $(date +%s) - T0 ))"

T0="$(date +%s)"
echo "=== blood check (workspace) ==="
(cd "${NATIVE_ROOT}" && "${BLOOD_EXE}" check --db "${SHARED_DB}")
record_step "Workspace check" "$(( $(date +%s) - T0 ))"

T0="$(date +%s)"
echo "=== blood lint --format=json (workspace) ==="
WS_LINT_OUT="$( (cd "${NATIVE_ROOT}" && "${BLOOD_EXE}" lint --format=json --db "${SHARED_DB}") )"
assert_strict_lint_json "workspace" "${WS_LINT_OUT}"
echo "Workspace lint clean: ${WS_LINT_OUT}"
record_step "Workspace strict lint" "$(( $(date +%s) - T0 ))"

T0="$(date +%s)"
echo "=== blood test (workspace) ==="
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
WS_TEST_OUT="$( (
  cd "${NATIVE_ROOT}" && "${BLOOD_EXE}" test \
    "--timeout=fractalpus_hooks.bb1_10000_event_synthetic_replay_parity 0..2499=120" \
    "--timeout=fractalpus_hooks.bb1_10000_event_synthetic_replay_parity 2500..4999=120" \
    "--timeout=fractalpus_hooks.bb1_10000_event_synthetic_replay_parity 5000..7499=120" \
    "--timeout=fractalpus_hooks.bb1_10000_event_synthetic_replay_parity 7500..9999=120" \
    --db "${SHARED_DB}" 2>&1
) )"
printf '%s\n' "${WS_TEST_OUT}"
TOTAL_TESTS="$(parse_test_count "workspace" "${WS_TEST_OUT}" "${WS_EXPECTED_SKIPPED}" "${HOST_OS}")"
if [ "${TOTAL_TESTS}" -lt 839 ]; then
  echo "ERROR: Expected at least 839 passed workspace tests, got ${TOTAL_TESTS}" >&2
  exit 1
fi
echo "Workspace parsed test count: ${TOTAL_TESTS} (sys_ffi OS-skipped=${WS_EXPECTED_SKIPPED})"
record_step "Workspace tests" "$(( $(date +%s) - T0 ))"

# 2. Dynamically discover extra packages outside workspace.blood members and 6 neg-compile roots.
PKG_LIST="${TMP_WORK}/all_packages.txt"
if ! find "${NATIVE_ROOT}" -type f -name 'package.blood' | LC_ALL=C sort > "${PKG_LIST}"; then
  echo "ERROR: find failed while discovering package.blood files" >&2
  exit 1
fi

is_workspace_member() {
  local rel="$1"
  grep -Fxq "${rel}" "${MEMBERS_FILE}"
}

T0="$(date +%s)"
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
  EXTRA_SLUG="$(printf '%s' "${rel}" | tr '/\\' '__')"
  EXTRA_DB="${DB_ROOT}/extra/${EXTRA_SLUG}"
  mkdir -p "${EXTRA_DB}"
  echo "=== Extra package: ${rel} (db=${EXTRA_DB}) ==="
  (cd "${pkg_dir}" && "${BLOOD_EXE}" check --db "${EXTRA_DB}")
  EXTRA_LINT="$( (cd "${pkg_dir}" && "${BLOOD_EXE}" lint --format=json --db "${EXTRA_DB}") )"
  assert_strict_lint_json "${rel}" "${EXTRA_LINT}"
  EXTRA_TEST_OUT="$( (cd "${pkg_dir}" && "${BLOOD_EXE}" test --db "${EXTRA_DB}" 2>&1) )"
  printf '%s\n' "${EXTRA_TEST_OUT}"
  EXTRA_TESTS="$(parse_test_count "${rel}" "${EXTRA_TEST_OUT}" "0" "${HOST_OS}")"
  TOTAL_TESTS=$(( TOTAL_TESTS + EXTRA_TESTS ))
  echo "Extra package ${rel} parsed test count: ${EXTRA_TESTS} (running total: ${TOTAL_TESTS})"
done < "${PKG_LIST}"
echo "Discovered and verified ${EXTRA_COUNT} extra package(s)."
record_step "Extra packages (${EXTRA_COUNT})" "$(( $(date +%s) - T0 ))"

echo "Total passed tests (executed + cached): ${TOTAL_TESTS} (sys_ffi OS-skipped=${WS_EXPECTED_SKIPPED})"
if [ "${TOTAL_TESTS}" -lt 860 ]; then
  echo "ERROR: Expected at least 860 passed tests, got ${TOTAL_TESTS}" >&2
  exit 1
fi

# 3. Negative-compile suite (all 12 parallel + 1 positive control).
T0="$(date +%s)"
echo "=== Negative-compile suite ==="
env -u BLOOD_DAEMON bash "${SCRIPT_DIR}/neg_compile.sh"
record_step "Negative-compile suite (12+1)" "$(( $(date +%s) - T0 ))"

# 4. Build unified CLI and standalone SmartScripts release binaries using shared DB.
build_release_bin() {
  local entry_point="$1"
  local bin_name="$2"
  local dest="$3"

  echo "=== Building ${bin_name} (--release, entry=${entry_point}) -> ${dest} ==="
  mkdir -p "$(dirname "${dest}")"
  (
    cd "${NATIVE_ROOT}"
    "${BLOOD_EXE}" build --release "${entry_point}" -o "${dest}" --db "${SHARED_DB}"
  )

  if [ ! -f "${dest}" ] || [ ! -s "${dest}" ]; then
    echo "ERROR: Expected built release binary not found or empty: ${dest}" >&2
    exit 1
  fi

  chmod +x "${dest}"
  echo "Built ${dest}"
}

T0="$(date +%s)"
build_release_bin "fractalpus_cli.main" "fractalpus_cli" "${UNIFIED_OUT}"
build_release_bin "smartscripts.main" "smartscripts" "${SMARTSCRIPTS_OUT}"
record_step "Release builds (cli + smartscripts)" "$(( $(date +%s) - T0 ))"

# 5. Smoke-test standalone SmartScripts binary (smartscripts/main.blood supports --version and packs list; no help/--help).
T0="$(date +%s)"
echo "=== Smoke-testing standalone SmartScripts binary ==="
SS_VER="$("${SMARTSCRIPTS_OUT}" --version 2>&1)"
echo "smartscripts --version => ${SS_VER}"
case "${SS_VER}" in
  *fractalpus-smartscripts*) ;;
  *)
    echo "ERROR: Expected 'fractalpus-smartscripts' in --version output, got: ${SS_VER}" >&2
    exit 1
    ;;
esac
SS_PACKS_JSON="$("${SMARTSCRIPTS_OUT}" packs list)"
if [ -z "$(printf '%s' "${SS_PACKS_JSON}" | tr -d '[:space:]')" ] || ! printf '%s' "${SS_PACKS_JSON}" | jq -se '
  length == 1
  and (.[0] | type == "object"
    and has("ok") and has("packs") and has("count")
    and (.ok | type == "boolean" and . == true)
    and (.packs | type == "array" and length >= 1)
    and (.count | type == "number" and . == floor)
    and (.count == (.packs | length)))
' >/dev/null; then
  echo "ERROR: Standalone smartscripts 'packs list' JSON contract check failed:" >&2
  printf '%s\n' "${SS_PACKS_JSON}" >&2
  exit 1
fi
assert_json_int_fields_raw "smartscripts packs list" "${SS_PACKS_JSON}" "count"
echo "Standalone SmartScripts smoke test passed."

# 6. Independent canonical 17-crate inventory from cli/package.blood.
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
if [ "${CRATE_COUNT}" -ne 17 ]; then
  echo "ERROR: Expected exactly 17 crates in canonical inventory, got ${CRATE_COUNT}" >&2
  exit 1
fi

EXPECTED_CRATES_JSON="$(jq -Rsc 'split("\n") | map(select(length > 0)) | sort' "${INV_FILE}")"

# 7. Verify unified CLI version --json.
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

echo "=== Verifying unified CLI version --json ==="
VER_JSON="$("${UNIFIED_OUT}" version --json)"
assert_single_json_obj "version --json" "${VER_JSON}"
if ! printf '%s' "${VER_JSON}" | jq -se '
  .[0] | has("ok") and has("unified") and has("crates")
  and (.ok | type == "boolean" and . == true)
  and (.unified | type == "boolean" and . == true)
  and (.crates | type == "number" and . == floor and . == 17)
  and (if has("version") then (.version | type == "string" and length > 0) else true end)
' >/dev/null; then
  echo "ERROR: version --json contract check failed:" >&2
  printf '%s\n' "${VER_JSON}" >&2
  exit 1
fi
assert_json_int_fields_raw "version --json" "${VER_JSON}" "crates"
echo "version --json passed: ${VER_JSON}"

# 8. Verify unified CLI self-test --json against independent 17-crate inventory.
echo "=== Verifying unified CLI self-test --json ==="
ST_JSON="$("${UNIFIED_OUT}" self-test --json)"
assert_single_json_obj "self-test --json" "${ST_JSON}"
if ! printf '%s' "${ST_JSON}" | jq -se --argjson expected "${EXPECTED_CRATES_JSON}" '
  .[0] |
  has("ok") and has("total") and has("passed") and has("crates")
  and (.ok | type == "boolean" and . == true)
  and (.total | type == "number" and . == floor and . == 17)
  and (.passed | type == "number" and . == floor and . == 17)
  and (.crates | type == "array" and length == 17)
  and (.crates | all(type == "string" and length > 0))
  and ((.crates | unique | length) == 17)
  and ((.crates | sort) == $expected)
' >/dev/null; then
  echo "ERROR: self-test --json contract check failed:" >&2
  printf '%s\n' "${ST_JSON}" >&2
  exit 1
fi
assert_json_int_fields_raw "self-test --json" "${ST_JSON}" "total passed"
echo "self-test --json passed."

# 9. Strict hooks safety allow & deny JSON checks (stdin JSON contract).
echo "=== Verifying hooks safety allow/deny ==="
ALLOW_JSON="$(printf '%s' '{"tool_name":"run_command","tool_input":{"CommandLine":"git status"}}' | "${UNIFIED_OUT}" hooks safety)"
assert_single_json_obj "hooks safety allow" "${ALLOW_JSON}"
if ! printf '%s' "${ALLOW_JSON}" | jq -se '.[0] | has("decision") and (.decision | type == "string" and . == "allow")' >/dev/null; then
  echo "ERROR: hooks safety allow check failed:" >&2
  printf '%s\n' "${ALLOW_JSON}" >&2
  exit 1
fi

DENY_JSON="$(printf '%s' '{"tool_name":"run_command","tool_input":{"CommandLine":"git push --force origin main"}}' | "${UNIFIED_OUT}" hooks safety)"
assert_single_json_obj "hooks safety deny" "${DENY_JSON}"
if ! printf '%s' "${DENY_JSON}" | jq -se '.[0] | has("decision") and (.decision | type == "string" and . == "deny")' >/dev/null; then
  echo "ERROR: hooks safety deny check failed:" >&2
  printf '%s\n' "${DENY_JSON}" >&2
  exit 1
fi
echo "hooks safety allow/deny checks passed."
record_step "Binary smoke & JSON contracts" "$(( $(date +%s) - T0 ))"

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
