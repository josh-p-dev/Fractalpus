#!/usr/bin/env bash
set -euo pipefail

# Record E2E CI timing telemetry, emit GITHUB_STEP_SUMMARY Markdown table,
# and enforce the <90s warm-cache E2E budget.
# Compatible with macOS Bash 3.2.

NOW_EPOCH="$(date +%s)"
JOB_START_EPOCH="${FP_JOB_START_EPOCH:-}"
case "${JOB_START_EPOCH}" in
  ''|0*|*[!0-9]*)
    echo "ERROR: FP_JOB_START_EPOCH must be set to a positive integer epoch-second timestamp (got '${JOB_START_EPOCH}')" >&2
    exit 1
    ;;
esac
# Check width first so an oversized timestamp cannot overflow shell arithmetic.
if [ "${#JOB_START_EPOCH}" -gt "${#NOW_EPOCH}" ] || [ "${JOB_START_EPOCH}" -gt "${NOW_EPOCH}" ]; then
  echo "ERROR: FP_JOB_START_EPOCH is in the future (${JOB_START_EPOCH} > ${NOW_EPOCH})" >&2
  exit 1
fi

CACHE_MODE="${FP_CACHE_MODE:-}"
case "${CACHE_MODE}" in
  warm|partial-db|cold) ;;
  *)
    echo "ERROR: FP_CACHE_MODE must be strictly one of 'warm', 'partial-db', or 'cold' (got '${CACHE_MODE}')" >&2
    exit 1
    ;;
esac

PHASE_SETUP="${FP_PHASE_SETUP_ELAPSED:-0}"
PHASE_BLOOD="${FP_PHASE_BLOOD_ELAPSED:-0}"
TEST_COUNT="${FP_TEST_COUNT_TOTAL:-unknown}"
CRATE_COUNT="${FP_CRATE_COUNT:-unknown}"
SUMMARY_ROWS_FILE="${FP_STEP_SUMMARY_FILE:-}"

TOTAL_ELAPSED=$(( NOW_EPOCH - JOB_START_EPOCH ))

TEARDOWN_ELAPSED=$(( TOTAL_ELAPSED - PHASE_SETUP - PHASE_BLOOD ))
if [ "${TEARDOWN_ELAPSED}" -lt 0 ]; then
  TEARDOWN_ELAPSED=0
fi

echo "=== Blood CI E2E Budget Telemetry ==="
echo "Cache mode:          ${CACHE_MODE}"
echo "Setup elapsed:       ${PHASE_SETUP}s"
echo "Blood phase elapsed: ${PHASE_BLOOD}s"
echo "Teardown+save:       ${TEARDOWN_ELAPSED}s"
echo "Total E2E elapsed:   ${TOTAL_ELAPSED}s"
echo "Total tests:         ${TEST_COUNT}"
echo "Unified crate count: ${CRATE_COUNT}"

if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
  {
    echo "## Blood Native CI Telemetry"
    echo ""
    echo "| Metric | Value |"
    echo "| --- | --- |"
    echo "| Cache mode | \`${CACHE_MODE}\` |"
    echo "| Setup phase | ${PHASE_SETUP}s |"
    echo "| Blood phase | ${PHASE_BLOOD}s |"
    echo "| Teardown + cache save | ${TEARDOWN_ELAPSED}s |"
    echo "| Total E2E elapsed | **${TOTAL_ELAPSED}s** |"
    echo "| Passed tests (including cached) | ${TEST_COUNT} |"
    echo "| Unified CLI crate count | ${CRATE_COUNT} |"
    if [ -n "${SUMMARY_ROWS_FILE}" ] && [ -f "${SUMMARY_ROWS_FILE}" ]; then
      echo ""
      echo "### Step Timings"
      echo ""
      echo "| Step | Elapsed |"
      echo "| --- | --- |"
      cat "${SUMMARY_ROWS_FILE}"
    fi
    echo ""
  } >> "${GITHUB_STEP_SUMMARY}"
fi

if [ "${CACHE_MODE}" = "warm" ] && [ "${TOTAL_ELAPSED}" -ge 90 ]; then
  ENFORCE_BUDGET="${FP_ENFORCE_E2E_BUDGET:-}"
  ENFORCE_BUDGET="${ENFORCE_BUDGET#"${ENFORCE_BUDGET%%[![:space:]]*}"}"
  ENFORCE_BUDGET="${ENFORCE_BUDGET%"${ENFORCE_BUDGET##*[![:space:]]}"}"
  case "${ENFORCE_BUDGET}" in
    1|[Tt][Rr][Uu][Ee]|[Yy][Ee][Ss]|[Oo][Nn])
      echo "::error::Warm-cache Blood CI E2E budget exceeded: ${TOTAL_ELAPSED}s >= 90s (setup=${PHASE_SETUP}s, blood=${PHASE_BLOOD}s)" >&2
      exit 1
      ;;
    *)
      echo "::warning::Warm-cache Blood CI E2E budget advisory: ${TOTAL_ELAPSED}s >= 90s (setup=${PHASE_SETUP}s, blood=${PHASE_BLOOD}s)" >&2
      exit 0
      ;;
  esac
fi

echo "E2E budget check passed (mode=${CACHE_MODE}, total=${TOTAL_ELAPSED}s)."
