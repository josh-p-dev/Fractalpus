#!/usr/bin/env bash
set -euo pipefail

# Install and verify the pinned Blood toolchain with lockfile drift checks,
# zero-symlink checks, and an on-disk integrity manifest.
# Compatible with macOS Bash 3.2.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

: "${FP_BLOOD_VERSION:?FP_BLOOD_VERSION is required}"
: "${FP_BLOOD_PLATFORM:?FP_BLOOD_PLATFORM is required}"
: "${FP_BLOOD_TOOLCHAIN_DIR:?FP_BLOOD_TOOLCHAIN_DIR is required}"
: "${FP_BLOOD_ARCHIVE:?FP_BLOOD_ARCHIVE is required}"
: "${FP_BLOOD_URL:?FP_BLOOD_URL is required}"
: "${FP_BLOOD_SHA256:?FP_BLOOD_SHA256 is required}"

FP_BLOOD_BIN_REL="${FP_BLOOD_BIN_REL:-blood}"
FP_BLOOD_STD_STORE_REL="${FP_BLOOD_STD_STORE_REL:-std-store}"
FP_CACHE_TC_HIT="${FP_CACHE_TC_HIT:-false}"

LOCK_VERSION_FILE="${REPO_ROOT}/fractalpus-native/toolchain/BLOOD_VERSION"
LOCK_JSON_FILE="${REPO_ROOT}/fractalpus-native/toolchain/toolchain.lock.json"
CHECKSUMS_FILE="${REPO_ROOT}/fractalpus-native/toolchain/SHA256SUMS.txt"

VERIFY_CACHE_ONLY=0
for arg in "$@"; do
  case "${arg}" in
    --verify-cache-only) VERIFY_CACHE_ONLY=1 ;;
    *)
      echo "ERROR: Unknown argument: ${arg}" >&2
      echo "Usage: $0 [--verify-cache-only]" >&2
      exit 2
      ;;
  esac
done

fail() {
  echo "ERROR: $*" >&2
  exit 1
}

warn() {
  echo "WARNING: $*" >&2
}

to_lower() {
  printf '%s' "$1" | tr '[:upper:]' '[:lower:]'
}

trim_ws() {
  printf '%s' "$1" | tr -d '\r\n' | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//'
}

sha256_file() {
  local target="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "${target}" | awk '{print tolower($1)}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "${target}" | awk '{print tolower($1)}'
  else
    fail "Neither sha256sum nor shasum is available"
  fi
}

checksums_get_sha() {
  # Avoid interval expressions, unsupported by older versions of mawk.
  awk -v target="$2" '
    {
      sub(/\r$/, "")
      sub(/^\*/, "", $2)
      if (NF == 2 && length($1) == 64 && $1 ~ /^[0-9A-Fa-f]+$/ && $2 == target) {
        print tolower($1)
        exit
      }
    }
  ' "$1"
}

archive_matches_payload() (
  # A single extraction covers the binary and the entire standard library,
  # including k2-std packs referenced by the small sysroot.k2 index.
  local archive="$1" bin="$2" store="$3" scratch payload
  scratch="$(mktemp -d "${RUNNER_TEMP:-/tmp}/fp-tc-check-XXXXXX")" || return 1
  trap 'rm -rf "${scratch}"' EXIT
  case "${archive}" in
    *.tar.gz|*.tgz) tar -xzf "${archive}" -C "${scratch}" || return 1 ;;
    *.zip) unzip -q "${archive}" -d "${scratch}" || return 1 ;;
    *) return 1 ;;
  esac
  payload="${scratch}"
  if [ ! -f "${payload}/${FP_BLOOD_BIN_REL}" ]; then
    set -- "${payload}"/*
    [ "$#" -eq 1 ] && [ -d "$1" ] || return 1
    payload="$1"
  fi
  cmp -s "${payload}/${FP_BLOOD_BIN_REL}" "${bin}" &&
    diff -qr "${payload}/${FP_BLOOD_STD_STORE_REL}" "${store}"
)

verify_version_banner_exact() {
  local ver_out="$1"
  local expected_ver="$2"
  printf '%s\n' "${ver_out}" | awk -v ver="${expected_ver}" '
    BEGIN {
      esc = ver
      gsub(/[.[*^$()+?{|\\]/, "\\\\&", esc)
      pat = "(^|[ \t])blood[ \t]+" esc "($|[ \t\\(])"
      found = 0
    }
    {
      line = $0
      sub(/\r$/, "", line)
      if (line ~ pat) {
        found = 1
        exit
      }
    }
    END {
      exit (found ? 0 : 1)
    }
  '
}

check_no_symlinks() {
  local dir="$1"
  local label="$2"
  local links=""
  if ! links="$(find "${dir}" -type l 2>/dev/null)"; then
    fail "find failed while scanning ${label} (${dir}) for symlinks"
  fi
  if [ -n "${links}" ]; then
    echo "Found forbidden symlink(s) in ${label} (${dir}):" >&2
    printf '%s\n' "${links}" >&2
    return 1
  fi
  return 0
}

manifest_get() {
  local file="$1"
  local key="$2"
  awk -F= -v k="${key}" '$1 == k { sub(/^[^=]*=/, ""); print; exit }' "${file}"
}

ensure_jq() {
  if command -v jq >/dev/null 2>&1; then
    return 0
  fi
  fail "jq is required for toolchain lockfile verification"
}

ensure_jq

[ -f "${LOCK_VERSION_FILE}" ] || fail "Missing ${LOCK_VERSION_FILE}"
[ -f "${LOCK_JSON_FILE}" ] || fail "Missing ${LOCK_JSON_FILE}"
[ -f "${CHECKSUMS_FILE}" ] || fail "Missing ${CHECKSUMS_FILE}"

# 1. Fail-closed lockfile drift check.
FILE_VERSION="$(trim_ws "$(cat "${LOCK_VERSION_FILE}")")"
LOCK_VERSION="$(jq -er '.version' "${LOCK_JSON_FILE}")"
LOCK_SHA256="$(jq -er --arg p "${FP_BLOOD_PLATFORM}" '.platforms[$p].sha256' "${LOCK_JSON_FILE}")"
LOCK_URL="$(jq -er --arg p "${FP_BLOOD_PLATFORM}" '(.platforms[$p].url // .url // empty)' "${LOCK_JSON_FILE}")"
LOCK_ARCHIVE="$(jq -er --arg p "${FP_BLOOD_PLATFORM}" '(.platforms[$p].archive // .archive // empty)' "${LOCK_JSON_FILE}")"
PINNED_BIN_SHA="$(jq -r --arg p "${FP_BLOOD_PLATFORM}" '(.platforms[$p].binary_sha256 // "")' "${LOCK_JSON_FILE}")"
PINNED_SYS_SHA="$(jq -r --arg p "${FP_BLOOD_PLATFORM}" '(.platforms[$p].sysroot_sha256 // "")' "${LOCK_JSON_FILE}")"

EXPECTED_SHA="$(to_lower "${FP_BLOOD_SHA256}")"
LOCK_SHA_LOWER="$(to_lower "${LOCK_SHA256}")"

[ "${FP_BLOOD_VERSION}" = "${FILE_VERSION}" ] || \
  fail "Version drift: FP_BLOOD_VERSION='${FP_BLOOD_VERSION}' != BLOOD_VERSION='${FILE_VERSION}'"
[ "${FP_BLOOD_VERSION}" = "${LOCK_VERSION}" ] || \
  fail "Version drift: FP_BLOOD_VERSION='${FP_BLOOD_VERSION}' != toolchain.lock.json .version='${LOCK_VERSION}'"
[ "${EXPECTED_SHA}" = "${LOCK_SHA_LOWER}" ] || \
  fail "SHA256 drift for ${FP_BLOOD_PLATFORM}: FP_BLOOD_SHA256='${EXPECTED_SHA}' != lockfile='${LOCK_SHA_LOWER}'"
[ -n "${LOCK_URL}" ] || fail "Missing url in ${LOCK_JSON_FILE} for platform ${FP_BLOOD_PLATFORM}"
[ "${FP_BLOOD_URL}" = "${LOCK_URL}" ] || \
  fail "URL drift for ${FP_BLOOD_PLATFORM}: FP_BLOOD_URL='${FP_BLOOD_URL}' != lockfile='${LOCK_URL}'"
[ -n "${LOCK_ARCHIVE}" ] || fail "Missing archive in ${LOCK_JSON_FILE} for platform ${FP_BLOOD_PLATFORM}"
[ "${FP_BLOOD_ARCHIVE}" = "${LOCK_ARCHIVE}" ] || \
  fail "Archive drift for ${FP_BLOOD_PLATFORM}: FP_BLOOD_ARCHIVE='${FP_BLOOD_ARCHIVE}' != lockfile='${LOCK_ARCHIVE}'"

CHECKSUMS_SHA="$(checksums_get_sha "${CHECKSUMS_FILE}" "${FP_BLOOD_ARCHIVE}")"
[ -n "${CHECKSUMS_SHA}" ] || fail "Archive '${FP_BLOOD_ARCHIVE}' not found in ${CHECKSUMS_FILE}"
[ "${EXPECTED_SHA}" = "${CHECKSUMS_SHA}" ] || \
  fail "SHA256 drift for ${FP_BLOOD_ARCHIVE}: FP_BLOOD_SHA256='${EXPECTED_SHA}' != SHA256SUMS.txt='${CHECKSUMS_SHA}'"

echo "Lockfile check passed: version=${FP_BLOOD_VERSION} platform=${FP_BLOOD_PLATFORM} sha256=${EXPECTED_SHA}"

TC_DIR="${FP_BLOOD_TOOLCHAIN_DIR}"
BLOOD_EXE="${TC_DIR}/${FP_BLOOD_BIN_REL}"
STD_STORE_DIR="${TC_DIR}/${FP_BLOOD_STD_STORE_REL}"
SYSROOT_FILE="${STD_STORE_DIR}/sysroot.k2"
MANIFEST_FILE="${TC_DIR}/.fp-toolchain-integrity.sha256"

verify_tree_and_manifest() {
  local dir="$1"
  local bin="${dir}/${FP_BLOOD_BIN_REL}"
  local store="${dir}/${FP_BLOOD_STD_STORE_REL}"
  local sysroot="${store}/sysroot.k2"
  local manifest="${dir}/.fp-toolchain-integrity.sha256"

  if [ -L "${dir}" ] || [ ! -d "${dir}" ]; then
    warn "Toolchain dir is missing or a symlink: ${dir}"
    return 1
  fi
  if [ -L "${bin}" ] || [ ! -f "${bin}" ] || [ ! -s "${bin}" ]; then
    warn "Blood binary missing, empty, or symlink: ${bin}"
    return 1
  fi
  if [ -L "${store}" ] || [ ! -d "${store}" ]; then
    warn "std-store directory missing or symlink: ${store}"
    return 1
  fi
  if [ -L "${sysroot}" ] || [ ! -f "${sysroot}" ] || [ ! -s "${sysroot}" ]; then
    warn "sysroot.k2 missing, empty, or symlink: ${sysroot}"
    return 1
  fi
  if ! check_no_symlinks "${dir}" "cached toolchain"; then
    return 1
  fi
  if [ -L "${manifest}" ] || [ ! -f "${manifest}" ] || [ ! -s "${manifest}" ]; then
    warn "Integrity manifest missing, empty, or symlink: ${manifest}"
    return 1
  fi

  local m_ver m_arch m_bin m_sys actual_bin actual_sys
  m_ver="$(trim_ws "$(manifest_get "${manifest}" "version")")"
  m_arch="$(to_lower "$(trim_ws "$(manifest_get "${manifest}" "archive_sha256")")")"
  m_bin="$(to_lower "$(trim_ws "$(manifest_get "${manifest}" "blood_bin_sha256")")")"
  m_sys="$(to_lower "$(trim_ws "$(manifest_get "${manifest}" "sysroot_sha256")")")"

  if [ "${m_ver}" != "${FP_BLOOD_VERSION}" ]; then
    warn "Manifest version mismatch: '${m_ver}' != '${FP_BLOOD_VERSION}'"
    return 1
  fi
  if [ "${m_arch}" != "${EXPECTED_SHA}" ]; then
    warn "Manifest archive_sha256 mismatch: '${m_arch}' != '${EXPECTED_SHA}'"
    return 1
  fi

  actual_bin="$(sha256_file "${bin}")"
  if [ -n "${PINNED_BIN_SHA}" ] && [ "${actual_bin}" != "$(to_lower "${PINNED_BIN_SHA}")" ]; then
    warn "blood binary sha256 does not match pinned lockfile binary_sha256"
    return 1
  fi
  if [ "${m_bin}" != "${actual_bin}" ]; then
    warn "Manifest blood_bin_sha256 mismatch: '${m_bin}' != '${actual_bin}'"
    return 1
  fi

  actual_sys="$(sha256_file "${sysroot}")"
  if [ -n "${PINNED_SYS_SHA}" ] && [ "${actual_sys}" != "$(to_lower "${PINNED_SYS_SHA}")" ]; then
    warn "sysroot.k2 sha256 does not match pinned lockfile sysroot_sha256"
    return 1
  fi
  if [ "${m_sys}" != "${actual_sys}" ]; then
    warn "Manifest sysroot_sha256 mismatch: '${m_sys}' != '${actual_sys}'"
    return 1
  fi

  # Independently authenticate extracted payload hashes against the repo-pinned verified archive.
  local verified_archive="${dir}/.fp-verified-archive/${FP_BLOOD_ARCHIVE}"
  if [ -L "${verified_archive}" ] || [ ! -f "${verified_archive}" ] || [ ! -s "${verified_archive}" ]; then
    warn "Missing independent verified archive: ${verified_archive}"
    return 1
  fi
  local actual_arch
  actual_arch="$(sha256_file "${verified_archive}")"
  if [ "${actual_arch}" != "${EXPECTED_SHA}" ]; then
    warn "Verified archive sha256 mismatch: '${actual_arch}' != '${EXPECTED_SHA}'"
    return 1
  fi
  if ! archive_matches_payload "${verified_archive}" "${bin}" "${store}"; then
    warn "Cached binary or standard library differs from authenticated archive payload"
    return 1
  fi

  return 0
}

if [ "${VERIFY_CACHE_ONLY}" -eq 1 ]; then
  if verify_tree_and_manifest "${TC_DIR}"; then
    echo "Cached Blood toolchain independently verified in ${TC_DIR}"
    exit 0
  fi
  fail "Cached Blood toolchain failed independent integrity verification in ${TC_DIR}"
fi

NEED_INSTALL="true"
TC_CACHE_REUSED="false"
if [ "${FP_CACHE_TC_HIT}" = "true" ]; then
  echo "Cache hit reported for toolchain; verifying integrity..."
  if verify_tree_and_manifest "${TC_DIR}"; then
    echo "Cached Blood toolchain integrity verified."
    NEED_INSTALL="false"
    TC_CACHE_REUSED="true"
  else
    warn "Cached toolchain failed verification; wiping ${TC_DIR} and re-downloading."
    rm -rf "${TC_DIR}"
  fi
fi

if [ "${NEED_INSTALL}" = "true" ]; then
  TMP_WORK="$(mktemp -d "${RUNNER_TEMP:-/tmp}/fp-tc-dl-XXXXXX")"
  cleanup() {
    rm -rf "${TMP_WORK}"
  }
  trap cleanup EXIT

  ARCHIVE_PATH="${TMP_WORK}/${FP_BLOOD_ARCHIVE}"
  EXTRACT_DIR="${TMP_WORK}/extract"
  mkdir -p "${EXTRACT_DIR}"

  echo "Downloading ${FP_BLOOD_URL}..."
  curl -fsSL -o "${ARCHIVE_PATH}" "${FP_BLOOD_URL}"

  ACTUAL_ARCHIVE_SHA="$(sha256_file "${ARCHIVE_PATH}")"
  if [ "${ACTUAL_ARCHIVE_SHA}" != "${EXPECTED_SHA}" ]; then
    fail "Archive SHA256 mismatch: got '${ACTUAL_ARCHIVE_SHA}', expected '${EXPECTED_SHA}'"
  fi
  echo "Verified archive SHA256: ${ACTUAL_ARCHIVE_SHA}"

  tar -xzf "${ARCHIVE_PATH}" -C "${EXTRACT_DIR}"

  # Handle optional single top-level directory inside the archive.
  TOP_LIST="${TMP_WORK}/top.txt"
  if ! find "${EXTRACT_DIR}" -mindepth 1 -maxdepth 1 > "${TOP_LIST}"; then
    fail "Failed to list extracted archive directory"
  fi
  TOP_COUNT="$(wc -l < "${TOP_LIST}" | tr -d '[:space:]')"
  PAYLOAD_DIR="${EXTRACT_DIR}"
  if [ "${TOP_COUNT}" = "1" ]; then
    SINGLE_ENTRY="$(sed -n '1p' "${TOP_LIST}")"
    if [ -d "${SINGLE_ENTRY}" ] && [ ! -L "${SINGLE_ENTRY}" ]; then
      PAYLOAD_DIR="${SINGLE_ENTRY}"
    fi
  fi

  # Verify extracted payload has regular non-empty files and zero symlinks.
  check_no_symlinks "${PAYLOAD_DIR}" "extracted toolchain" || fail "Archive contained symlinks"
  [ -f "${PAYLOAD_DIR}/${FP_BLOOD_BIN_REL}" ] && [ ! -L "${PAYLOAD_DIR}/${FP_BLOOD_BIN_REL}" ] && [ -s "${PAYLOAD_DIR}/${FP_BLOOD_BIN_REL}" ] || \
    fail "Extracted blood binary missing/empty/symlink: ${PAYLOAD_DIR}/${FP_BLOOD_BIN_REL}"
  [ -d "${PAYLOAD_DIR}/${FP_BLOOD_STD_STORE_REL}" ] && [ ! -L "${PAYLOAD_DIR}/${FP_BLOOD_STD_STORE_REL}" ] || \
    fail "Extracted std-store missing/symlink: ${PAYLOAD_DIR}/${FP_BLOOD_STD_STORE_REL}"
  [ -f "${PAYLOAD_DIR}/${FP_BLOOD_STD_STORE_REL}/sysroot.k2" ] && [ ! -L "${PAYLOAD_DIR}/${FP_BLOOD_STD_STORE_REL}/sysroot.k2" ] && [ -s "${PAYLOAD_DIR}/${FP_BLOOD_STD_STORE_REL}/sysroot.k2" ] || \
    fail "Extracted sysroot.k2 missing/empty/symlink: ${PAYLOAD_DIR}/${FP_BLOOD_STD_STORE_REL}/sysroot.k2"

  rm -rf "${TC_DIR}"
  mkdir -p "$(dirname "${TC_DIR}")"
  mv "${PAYLOAD_DIR}" "${TC_DIR}"
  chmod +x "${BLOOD_EXE}"

  # Persist SHA-256-verified archive so subsequent warm cache hits independently authenticate payload hashes.
  mkdir -p "${TC_DIR}/.fp-verified-archive"
  cp "${ARCHIVE_PATH}" "${TC_DIR}/.fp-verified-archive/${FP_BLOOD_ARCHIVE}"

  BIN_SHA="$(sha256_file "${BLOOD_EXE}")"
  SYS_SHA="$(sha256_file "${SYSROOT_FILE}")"
  cat > "${MANIFEST_FILE}" <<EOF
version=${FP_BLOOD_VERSION}
archive_sha256=${EXPECTED_SHA}
blood_bin_sha256=${BIN_SHA}
sysroot_sha256=${SYS_SHA}
EOF
  echo "Installed Blood ${FP_BLOOD_VERSION} to ${TC_DIR} and wrote ${MANIFEST_FILE}"
fi

# Verify executable reports exact expected version token.
chmod +x "${BLOOD_EXE}"
VER_OUT="$("${BLOOD_EXE}" --version 2>&1)" || fail "blood --version failed: ${VER_OUT}"
echo "blood --version => ${VER_OUT}"
if ! verify_version_banner_exact "${VER_OUT}" "${FP_BLOOD_VERSION}"; then
  fail "Unexpected version output '${VER_OUT}' (expected exact token 'blood ${FP_BLOOD_VERSION}')"
fi

# Export to GitHub Actions env/path when set.
if [ -n "${GITHUB_ENV:-}" ]; then
  printf 'FP_BLOOD_BIN=%s\n' "${BLOOD_EXE}" >> "${GITHUB_ENV}"
  printf 'FP_TC_CACHE_REUSED=%s\n' "${TC_CACHE_REUSED}" >> "${GITHUB_ENV}"
fi
if [ -n "${GITHUB_PATH:-}" ]; then
  printf '%s\n' "$(dirname "${BLOOD_EXE}")" >> "${GITHUB_PATH}"
fi
