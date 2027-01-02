#!/bin/sh
set -eu

REPO_SLUG="josh-p-dev/Fractalpus"
TAG="${FRACTALPUS_TAG:-latest}"
BASE_URL="${FRACTALPUS_BASE_URL:-}"
DRY_RUN=0
TMP_DIR=""

die() { printf 'Error: %s\n' "$1" >&2; exit 1; }
cleanup() { if [ -n "$TMP_DIR" ] && [ -d "$TMP_DIR" ]; then rm -rf "$TMP_DIR"; fi; }
trap cleanup EXIT INT TERM

usage() {
    cat <<'EOF'
Usage: install.sh [--tag <vX.Y.Z|latest>] [--base-url <url>] [--dry-run] [-- ARGS...]
Thin POSIX bootstrapper: verifies SHA-256 checksums, then runs:
  fractalpus-native self-install "$@"
Env: FRACTALPUS_TAG, FRACTALPUS_BASE_URL
EOF
}

detect_platform() {
    raw_os="$(uname -s 2>/dev/null || printf 'unknown')"
    raw_arch="$(uname -m 2>/dev/null || printf 'unknown')"
    case "${raw_os}:${raw_arch}" in
        Linux:x86_64|Linux:amd64) OS="linux"; ARCH="x86_64"; SHORT_ALIAS="fractalpus-native-linux-x64" ;;
        Linux:arm64|Linux:aarch64) OS="linux"; ARCH="aarch64"; SHORT_ALIAS="" ;;
        Darwin:x86_64|Darwin:amd64) OS="darwin"; ARCH="x86_64"; SHORT_ALIAS="" ;;
        Darwin:arm64|Darwin:aarch64) OS="darwin"; ARCH="arm64"; SHORT_ALIAS="fractalpus-native-macos-arm64" ;;
        *) die "Unsupported platform: ${raw_os}/${raw_arch}" ;;
    esac
    ASSET="fractalpus-native-${OS}-${ARCH}"
}

fetch() {
    case "$1" in
        file://*)
            local_path="${1#file://}"
            [ -f "$local_path" ] || return 1
            cp "$local_path" "$2"; return 0 ;;
    esac
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL "$1" -o "$2"
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$2" "$1"
    else
        die "Neither curl nor wget is available."
    fi
}

compute_sha256() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | awk '{print $1}'
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$1" | awk '{print $1}'
    else
        die "Neither sha256sum nor shasum is available; refusing unverified binary."
    fi
}

lookup_sha256() {
    awk -v tgt="$2" '
        NF >= 2 { n = $2; sub(/^\*/, "", n); if (n == tgt) { print $1; exit 0 } }
        END { exit 1 }
    ' "$1" 2>/dev/null || return 1
}

resolve_base_url() {
    if [ -n "$BASE_URL" ]; then
        printf '%s' "${BASE_URL%/}"
    elif [ "$TAG" = "latest" ]; then
        printf 'https://github.com/%s/releases/latest/download' "$REPO_SLUG"
    else
        printf 'https://github.com/%s/releases/download/%s' "$REPO_SLUG" "$TAG"
    fi
}

while [ $# -gt 0 ]; do
    case "$1" in
        --tag) [ $# -ge 2 ] || die "--tag requires a value"; TAG="$2"; shift 2 ;;
        --base-url) [ $# -ge 2 ] || die "--base-url requires a value"; BASE_URL="$2"; shift 2 ;;
        --dry-run) DRY_RUN=1; shift ;;
        -h|--help) usage; exit 0 ;;
        --) shift; break ;;
        *) break ;;
    esac
done

detect_platform
RESOLVED_BASE="$(resolve_base_url)"

if [ "$DRY_RUN" -eq 1 ]; then
    printf 'dry-run: platform=%s-%s asset=%s base_url=%s\n' "$OS" "$ARCH" "$ASSET" "$RESOLVED_BASE"
    printf 'Sums manifest: %s/SHA256SUMS.txt\n' "$RESOLVED_BASE"
    printf 'dry-run: exec=%s self-install' "$ASSET"
    for arg in "$@"; do printf ' %s' "$arg"; done
    printf '\n'
    exit 0
fi

TMP_DIR="$(mktemp -d)"
SUMS_PATH="${TMP_DIR}/SHA256SUMS.txt"
if ! fetch "${RESOLVED_BASE}/fractalpus-native-SHA256SUMS.txt" "$SUMS_PATH"; then
    fetch "${RESOLVED_BASE}/SHA256SUMS.txt" "$SUMS_PATH" || die "Failed to fetch SHA256SUMS.txt from ${RESOLVED_BASE}"
fi

EXPECTED="$(lookup_sha256 "$SUMS_PATH" "$ASSET" || true)"
if [ -z "$EXPECTED" ] && [ -n "$SHORT_ALIAS" ]; then
    ASSET="$SHORT_ALIAS"
    EXPECTED="$(lookup_sha256 "$SUMS_PATH" "$ASSET" || true)"
fi
[ -n "$EXPECTED" ] || die "Missing checksum entry for ${ASSET} in SHA256SUMS.txt"

BIN_PATH="${TMP_DIR}/${ASSET}"
fetch "${RESOLVED_BASE}/${ASSET}" "$BIN_PATH" || die "Failed to fetch ${ASSET} from ${RESOLVED_BASE}"
ACTUAL="$(compute_sha256 "$BIN_PATH")"
[ "$ACTUAL" = "$EXPECTED" ] || die "SHA-256 mismatch for ${ASSET}: expected ${EXPECTED}, got ${ACTUAL}"

chmod 755 "$BIN_PATH"
exec "$BIN_PATH" self-install "$@"
