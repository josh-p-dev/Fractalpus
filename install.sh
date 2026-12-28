#!/usr/bin/env bash
set -euo pipefail

REPO_SLUG="josh-p-dev/Fractalpus"
TAG="latest"
INSTALL_DIR="${HOME:+${HOME}/.local/bin}"
PLUGIN_DIR="${HOME:+${HOME}/.gemini/config/plugins/fractalpus}"
BASE_URL=""
TARGETS="native"
RESCUE_MODE=0
NATIVE_ONLY=0
DRY_RUN=0
SKIP_PATH_UPDATE=0

STAGING_DIR=""
STAGING_PARENT=""
PREV_DIR=""
LOCK_FILE=""
LOCK_HELD=0
PLUGIN_LOCK_FILE=""
PLUGIN_LOCK_HELD=0
ROLLBACK_ARMED=0
HAD_PREV_BIN=0
HAD_PREV_BIN_TYPE="none"
HAD_PREV_BIN_TARGET=""
HAD_PREV_ALIAS_TYPE="none"
HAD_PREV_ALIAS_TARGET=""
HAD_PREV_PLUGIN=0

usage() {
    cat <<'EOF'
Usage: install.sh [OPTIONS]

Install or upgrade the Fractalpus native binary and plugin assets.

Options:
  --tag <vX.Y.Z|latest>   Release tag to install (default: latest)
  --install-dir <path>    Binary install directory (default: $HOME/.local/bin)
  --plugin-dir <path>     Plugin asset directory (default: $HOME/.gemini/config/plugins/fractalpus)
  --base-url <url>        Override release base URL (file://, http://127.0.0.1, http://localhost, https://)
  --targets <native>      Install target (default: native unified binary)
  --rescue                Run full v3.5-v4.0.0 split-brain rescue & emit parity receipt
  --native-only           Install ONLY fractalpus-native binary + alias + PATH + canary (skip plugin & Python sync)
  --dry-run               Print resolved plan without modifying any files
  --skip-path-update      Do not modify shell profile PATH entries
  -h, --help              Show this help message and exit
EOF
}

die() {
    printf 'Error: %s\n' "$1" >&2
    exit 1
}

log() {
    printf '%s\n' "$1"
}

require_value() {
    local opt="$1"
    local val="${2:-}"
    if [ -z "$val" ]; then
        die "Option ${opt} requires a non-empty argument."
    fi
    case "$val" in
        -*)
            die "Option ${opt} received flag-like value '${val}'; pass an explicit value."
            ;;
    esac
}

canonicalize_parent_preserve_leaf() {
    local raw="$1"
    local cur="" rest="" seg=""
    local segs=()
    local count=0 idx=0 next=""
    if [ -z "$raw" ]; then
        printf ''
        return 0
    fi
    case "$raw" in
        /*)
            cur="/"
            rest="${raw#/}"
            ;;
        *)
            cur="$(pwd -P)"
            rest="$raw"
            ;;
    esac
    # Collect non-empty, non-'.' segments left-to-right.
    while [ -n "$rest" ]; do
        case "$rest" in
            */*)
                seg="${rest%%/*}"
                rest="${rest#*/}"
                ;;
            *)
                seg="$rest"
                rest=""
                ;;
        esac
        case "$seg" in
            ""|.)
                continue
                ;;
            *)
                segs[$count]="$seg"
                count=$((count + 1))
                ;;
        esac
    done
    if [ "$count" -eq 0 ]; then
        printf '%s' "$cur"
        return 0
    fi
    # Walk segments left-to-right, resolving existing parent directories physically BEFORE
    # collapsing '..' (never collapsing '..' lexically across intermediate symlinks), while
    # preserving the terminal non-'..' leaf un-dereferenced so [ -L "$PLUGIN_DIR" ] works.
    local cur_is_real_dir=1
    idx=0
    while [ "$idx" -lt "$count" ]; do
        seg="${segs[$idx]}"
        if [ "$idx" -eq $((count - 1)) ] && [ "$seg" != ".." ]; then
            if [ "$cur" = "/" ]; then
                cur="/${seg}"
            else
                cur="${cur}/${seg}"
            fi
            break
        fi
        if [ "$seg" = ".." ]; then
            if [ "$cur_is_real_dir" -ne 1 ]; then
                die "Refusing ambiguous path containing '..' through non-existent directory '${cur}' in '${raw}'."
            fi
            if [ -d "$cur" ]; then
                cur="$(cd -P "$cur" && pwd -P)" \
                    || die "Failed to physically resolve directory '${cur}' in '${raw}'."
            fi
            cur="$(dirname "$cur")"
            if [ -d "$cur" ]; then
                cur="$(cd -P "$cur" && pwd -P)" \
                    || die "Failed to physically resolve parent directory '${cur}' in '${raw}'."
                cur_is_real_dir=1
            fi
        else
            if [ "$cur" = "/" ]; then
                next="/${seg}"
            else
                next="${cur}/${seg}"
            fi
            if [ -d "$next" ]; then
                cur="$(cd -P "$next" && pwd -P)" \
                    || die "Failed to physically resolve directory '${next}' in '${raw}'."
                cur_is_real_dir=1
            else
                cur="$next"
                cur_is_real_dir=0
            fi
        fi
        idx=$((idx + 1))
    done
    printf '%s' "$cur"
}

paths_overlap() {
    local a="${1%/}"
    local b="${2%/}"
    [ -n "$a" ] || a="/"
    [ -n "$b" ] || b="/"
    if [ "$a" = "$b" ] || [ "$a" = "/" ] || [ "$b" = "/" ]; then
        return 0
    fi
    case "$a" in
        "${b}/"*) return 0 ;;
    esac
    case "$b" in
        "${a}/"*) return 0 ;;
    esac
    return 1
}

fs_is_case_insensitive() {
    local dir="$1"
    local base flipped test_path uname_s
    uname_s="$(uname -s 2>/dev/null || true)"
    case "$uname_s" in
        Darwin|MINGW*|MSYS*|CYGWIN*)
            return 0
            ;;
    esac
    base="$(basename "$dir")"
    flipped="$(printf '%s' "$base" | tr '[:lower:][:upper:]' '[:upper:][:lower:]')"
    if [ "$flipped" != "$base" ]; then
        test_path="$(dirname "$dir")/${flipped}"
        if [ "$dir" -ef "$test_path" ]; then
            return 0
        fi
    fi
    return 1
}

physical_paths_overlap() {
    local pa="$1"
    local pb="$2"
    local ex_a="$pa" tail_a="" ex_b="$pb" tail_b=""
    local anc=""

    if paths_overlap "$pa" "$pb"; then
        return 0
    fi

    # Find deepest existing ancestor + non-existing tail for both paths.
    while [ ! -e "$ex_a" ] && [ ! -L "$ex_a" ] && [ "$ex_a" != "/" ]; do
        if [ -z "$tail_a" ]; then
            tail_a="$(basename "$ex_a")"
        else
            tail_a="$(basename "$ex_a")/${tail_a}"
        fi
        ex_a="$(dirname "$ex_a")"
    done
    while [ ! -e "$ex_b" ] && [ ! -L "$ex_b" ] && [ "$ex_b" != "/" ]; do
        if [ -z "$tail_b" ]; then
            tail_b="$(basename "$ex_b")"
        else
            tail_b="$(basename "$ex_b")/${tail_b}"
        fi
        ex_b="$(dirname "$ex_b")"
    done

    # Dereference existing directory leaves physically BEFORE lexical/ancestor checks
    # so terminal symlinks (e.g. /dev/fd -> /proc/<pid>/fd or symlink into plugin/skills/bin)
    # cannot escape overlap detection.
    if [ -d "$ex_a" ]; then
        ex_a="$(cd -P "$ex_a" && pwd -P)" \
            || die "Failed to physically resolve existing directory '${ex_a}'."
    fi
    if [ -d "$ex_b" ]; then
        ex_b="$(cd -P "$ex_b" && pwd -P)" \
            || die "Failed to physically resolve existing directory '${ex_b}'."
    fi

    local phys_a phys_b
    if [ -z "$tail_a" ]; then
        phys_a="$ex_a"
    elif [ "$ex_a" = "/" ]; then
        phys_a="/${tail_a}"
    else
        phys_a="${ex_a}/${tail_a}"
    fi
    if [ -z "$tail_b" ]; then
        phys_b="$ex_b"
    elif [ "$ex_b" = "/" ]; then
        phys_b="/${tail_b}"
    else
        phys_b="${ex_b}/${tail_b}"
    fi
    if paths_overlap "$phys_a" "$phys_b"; then
        return 0
    fi

    # Check if ex_b is physically identical to ex_a or any ancestor of ex_a (when pb has no non-existing tail).
    if [ -z "$tail_b" ]; then
        anc="$ex_a"
        while :; do
            if [ "$anc" -ef "$ex_b" ]; then
                return 0
            fi
            [ "$anc" = "/" ] && break
            anc="$(dirname "$anc")"
        done
    fi

    # Symmetric check: ex_a is physically identical to ex_b or any ancestor of ex_b (when pa has no non-existing tail).
    if [ -z "$tail_a" ]; then
        anc="$ex_b"
        while :; do
            if [ "$anc" -ef "$ex_a" ]; then
                return 0
            fi
            [ "$anc" = "/" ] && break
            anc="$(dirname "$anc")"
        done
    fi

    # If both share the same physical deepest existing ancestor, compare tails (case-insensitively on case-insensitive FS).
    if [ "$ex_a" -ef "$ex_b" ]; then
        if [ -z "$tail_a" ] || [ -z "$tail_b" ]; then
            return 0
        fi
        if paths_overlap "/${tail_a}" "/${tail_b}"; then
            return 0
        fi
        if fs_is_case_insensitive "$ex_a"; then
            local la lb
            la="$(printf '%s' "$tail_a" | tr '[:upper:]' '[:lower:]')"
            lb="$(printf '%s' "$tail_b" | tr '[:upper:]' '[:lower:]')"
            if paths_overlap "/${la}" "/${lb}"; then
                return 0
            fi
        fi
    fi

    return 1
}

path_is_same_or_under() {
    local p="${1%/}"
    local base="${2%/}"
    [ -n "$p" ] || p="/"
    [ -n "$base" ] || base="/"
    if [ "$p" = "$base" ] || [ "$base" = "/" ]; then
        return 0
    fi
    case "$p" in
        "${base}/"*) return 0 ;;
    esac
    return 1
}

resolve_physical_path_deepest() {
    local p="$1"
    local ex="$p" tail=""
    while [ ! -e "$ex" ] && [ ! -L "$ex" ] && [ "$ex" != "/" ]; do
        if [ -z "$tail" ]; then
            tail="$(basename "$ex")"
        else
            tail="$(basename "$ex")/${tail}"
        fi
        ex="$(dirname "$ex")"
    done
    if [ -d "$ex" ]; then
        ex="$(cd -P "$ex" && pwd -P)" \
            || die "Failed to physically resolve existing directory '${ex}'."
    elif [ -e "$ex" ] && [ ! -L "$ex" ]; then
        local par
        par="$(cd -P "$(dirname "$ex")" && pwd -P)" \
            || die "Failed to physically resolve parent directory of '${ex}'."
        if [ "$par" = "/" ]; then
            ex="/$(basename "$ex")"
        else
            ex="${par}/$(basename "$ex")"
        fi
    fi
    if [ -z "$tail" ]; then
        printf '%s' "$ex"
    elif [ "$ex" = "/" ]; then
        printf '/%s' "$tail"
    else
        printf '%s/%s' "$ex" "$tail"
    fi
}

path_traverses_dir() {
    # Returns 0 iff walking raw_path left-to-right across every intermediate component,
    # symlink hop, and '..' segment enters or equals forbidden_dir (before collapsing '..').
    local raw_path="$1"
    local forbidden_dir="$2"
    local forb_lex forb_phys
    forb_lex="$(canonicalize_parent_preserve_leaf "$forbidden_dir")"
    forb_phys="$(resolve_physical_path_deepest "$forb_lex")"

    local cur="" rest="" seg="" next="" target="" cur_phys=""
    local hops=0
    case "$raw_path" in
        /*)
            cur="/"
            rest="${raw_path#/}"
            ;;
        *)
            cur="$(pwd -P)"
            rest="$raw_path"
            ;;
    esac

    if path_is_same_or_under "$cur" "$forb_lex" || path_is_same_or_under "$cur" "$forb_phys" \
        || { [ -e "$forb_phys" ] && [ "$cur" -ef "$forb_phys" ]; }; then
        return 0
    fi

    while [ -n "$rest" ]; do
        case "$rest" in
            */*)
                seg="${rest%%/*}"
                rest="${rest#*/}"
                ;;
            *)
                seg="$rest"
                rest=""
                ;;
        esac
        case "$seg" in
            ""|.)
                continue
                ;;
            ..)
                cur="$(dirname "$cur")"
                if [ -d "$cur" ]; then
                    cur="$(cd -P "$cur" && pwd -P)" \
                        || die "Failed to physically resolve directory '${cur}'."
                fi
                if path_is_same_or_under "$cur" "$forb_lex" || path_is_same_or_under "$cur" "$forb_phys" \
                    || { [ -e "$forb_phys" ] && [ "$cur" -ef "$forb_phys" ]; }; then
                    return 0
                fi
                continue
                ;;
        esac
        if [ "$cur" = "/" ]; then
            next="/${seg}"
        else
            next="${cur}/${seg}"
        fi
        if path_is_same_or_under "$next" "$forb_lex" || path_is_same_or_under "$next" "$forb_phys" \
            || { [ -e "$forb_phys" ] && [ "$next" -ef "$forb_phys" ]; }; then
            return 0
        fi
        if [ -L "$next" ]; then
            hops=$((hops + 1))
            if [ "$hops" -gt 32 ]; then
                die "Refusing path '${raw_path}': symlink chain exceeded maximum depth (32)."
            fi
            target="$(readlink "$next")" \
                || die "Failed to read symlink target for '${next}'."
            case "$target" in
                /*)
                    cur="/"
                    if [ -n "$rest" ]; then
                        rest="${target#/}/${rest}"
                    else
                        rest="${target#/}"
                    fi
                    ;;
                *)
                    if [ -n "$rest" ]; then
                        rest="${target}/${rest}"
                    else
                        rest="${target}"
                    fi
                    ;;
            esac
            continue
        fi
        cur="$next"
        if [ -d "$cur" ]; then
            cur_phys="$(cd -P "$cur" && pwd -P)" \
                || die "Failed to physically resolve directory '${cur}'."
            if path_is_same_or_under "$cur_phys" "$forb_lex" || path_is_same_or_under "$cur_phys" "$forb_phys" \
                || { [ -e "$forb_phys" ] && [ "$cur_phys" -ef "$forb_phys" ]; }; then
                return 0
            fi
            cur="$cur_phys"
        fi
    done
    return 1
}

validate_non_overlapping_destinations() {
    if physical_paths_overlap "$INSTALL_DIR" "$PLUGIN_DIR" \
        || path_traverses_dir "$INSTALL_DIR" "$PLUGIN_DIR" \
        || path_traverses_dir "$PLUGIN_DIR" "$INSTALL_DIR" \
        || { [ -n "${RAW_INSTALL_DIR:-}" ] && path_traverses_dir "$RAW_INSTALL_DIR" "$PLUGIN_DIR"; } \
        || { [ -n "${RAW_PLUGIN_DIR:-}" ] && path_traverses_dir "$RAW_PLUGIN_DIR" "$INSTALL_DIR"; }; then
        die "Refusing overlapping or plugin-dependent --install-dir ('${INSTALL_DIR}') and --plugin-dir ('${PLUGIN_DIR}'); destinations must be disjoint trees."
    fi
    if physical_paths_overlap "$PREV_DIR" "$PLUGIN_DIR" \
        || path_traverses_dir "$PREV_DIR" "$PLUGIN_DIR" \
        || path_traverses_dir "$PLUGIN_DIR" "$PREV_DIR"; then
        die "Refusing overlapping rollback snapshot ('${PREV_DIR}') and --plugin-dir ('${PLUGIN_DIR}'); destinations must be disjoint trees."
    fi
    if [ -n "${STAGING_PARENT:-}" ]; then
        if physical_paths_overlap "$INSTALL_DIR" "$STAGING_PARENT" \
            || path_traverses_dir "$INSTALL_DIR" "$STAGING_PARENT" \
            || path_traverses_dir "$STAGING_PARENT" "$INSTALL_DIR"; then
            die "Refusing overlapping --install-dir ('${INSTALL_DIR}') and staging directory ('${STAGING_PARENT}'); destinations must be disjoint trees."
        fi
        if physical_paths_overlap "$PREV_DIR" "$STAGING_PARENT" \
            || path_traverses_dir "$PREV_DIR" "$STAGING_PARENT" \
            || path_traverses_dir "$STAGING_PARENT" "$PREV_DIR"; then
            die "Refusing overlapping rollback snapshot ('${PREV_DIR}') and staging directory ('${STAGING_PARENT}'); destinations must be disjoint trees."
        fi
        if physical_paths_overlap "$STAGING_PARENT" "$PLUGIN_DIR" \
            || path_traverses_dir "$STAGING_PARENT" "$PLUGIN_DIR" \
            || path_traverses_dir "$PLUGIN_DIR" "$STAGING_PARENT"; then
            die "Refusing overlapping staging directory ('${STAGING_PARENT}') and --plugin-dir ('${PLUGIN_DIR}'); destinations must be disjoint trees."
        fi
    fi
}

parse_args() {
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --tag)
                [ "$#" -ge 2 ] || die "Option --tag requires an argument."
                require_value "--tag" "$2"
                TAG="$2"
                shift 2
                ;;
            --tag=*)
                TAG="${1#--tag=}"
                require_value "--tag" "$TAG"
                shift
                ;;
            --install-dir)
                [ "$#" -ge 2 ] || die "Option --install-dir requires an argument."
                require_value "--install-dir" "$2"
                INSTALL_DIR="$2"
                shift 2
                ;;
            --install-dir=*)
                INSTALL_DIR="${1#--install-dir=}"
                require_value "--install-dir" "$INSTALL_DIR"
                shift
                ;;
            --plugin-dir)
                [ "$#" -ge 2 ] || die "Option --plugin-dir requires an argument."
                require_value "--plugin-dir" "$2"
                PLUGIN_DIR="$2"
                shift 2
                ;;
            --plugin-dir=*)
                PLUGIN_DIR="${1#--plugin-dir=}"
                require_value "--plugin-dir" "$PLUGIN_DIR"
                shift
                ;;
            --base-url)
                [ "$#" -ge 2 ] || die "Option --base-url requires an argument."
                require_value "--base-url" "$2"
                BASE_URL="$2"
                shift 2
                ;;
            --base-url=*)
                BASE_URL="${1#--base-url=}"
                require_value "--base-url" "$BASE_URL"
                shift
                ;;
            --targets)
                [ "$#" -ge 2 ] || die "Option --targets requires an argument."
                require_value "--targets" "$2"
                TARGETS="$2"
                shift 2
                ;;
            --targets=*)
                TARGETS="${1#--targets=}"
                require_value "--targets" "$TARGETS"
                shift
                ;;
            --rescue)
                RESCUE_MODE=1
                shift
                ;;
            --native-only)
                NATIVE_ONLY=1
                shift
                ;;
            --dry-run)
                DRY_RUN=1
                shift
                ;;
            --skip-path-update)
                SKIP_PATH_UPDATE=1
                shift
                ;;
            -h|--help)
                usage
                exit 0
                ;;
            *)
                die "Unknown option: $1 (use --help for usage)"
                ;;
        esac
    done

    if [ -z "$INSTALL_DIR" ]; then
        die "Install directory could not be determined (set HOME or pass --install-dir)."
    fi
    if [ -z "$PLUGIN_DIR" ]; then
        die "Plugin directory could not be determined (set HOME or pass --plugin-dir)."
    fi
    if [ "$TARGETS" != "native" ]; then
        die "Unsupported --targets value '${TARGETS}'. Only 'native' (unified fractalpus-native binary) is supported."
    fi
}

detect_platform() {
    local raw_os raw_arch
    raw_os="$(uname -s)"
    raw_arch="$(uname -m)"

    case "${raw_os}:${raw_arch}" in
        Linux:x86_64|Linux:amd64)
            OS="linux"
            ARCH="x86_64"
            ;;
        Darwin:arm64|Darwin:aarch64)
            OS="macos"
            ARCH="arm64"
            ;;
        *)
            die "Unsupported platform: ${raw_os}/${raw_arch}. Published release assets: fractalpus-native-windows-x86_64.exe (or fractalpus-native-win-x64.exe), fractalpus-native-linux-x86_64 (or fractalpus-native-linux-x64), fractalpus-native-macos-arm64."
            ;;
    esac
}

detect_sha256_tool() {
    if command -v sha256sum >/dev/null 2>&1; then
        SHA256_TOOL="sha256sum"
    elif command -v shasum >/dev/null 2>&1; then
        SHA256_TOOL="shasum"
    else
        die "Neither sha256sum nor shasum is available; failing closed."
    fi
}

normalize_base_url() {
    local url="${1%/}"
    BASE_SCHEME=""
    BASE_FILE_DIR=""

    case "$url" in
        file://*)
            BASE_SCHEME="file"
            local path="${url#file://}"
            case "$path" in
                /*) ;;
                *)  die "Invalid file:// base URL (must use absolute path): ${url}" ;;
            esac
            # Normalize Windows drive-letter paths like file:///C:/... -> /c/...
            if printf '%s' "$path" | grep -Eq '^/[A-Za-z]:/'; then
                local drive rest
                drive="$(printf '%s' "${path:1:1}" | tr '[:upper:]' '[:lower:]')"
                rest="${path:3}"
                path="/${drive}/${rest}"
            fi
            case "$path" in
                */../*|*/..|../*|..)
                    die "Refusing file:// base URL containing parent traversal: ${url}"
                    ;;
            esac
            BASE_FILE_DIR="$path"
            BASE_URL="file://${path}"
            ;;
        https://*)
            BASE_SCHEME="https"
            BASE_URL="$url"
            ;;
        http://*)
            if ! printf '%s\n' "$url" | grep -Eq '^http://(127\.0\.0\.1|localhost)(:[0-9]+)?(/.*)?$'; then
                die "Unsupported or insecure --base-url scheme: ${url} (allowed: file://, http://127.0.0.1, http://localhost, https://)."
            fi
            BASE_SCHEME="http-loopback"
            BASE_URL="$url"
            ;;
        *)
            die "Unsupported or insecure --base-url scheme: ${url} (allowed: file://, http://127.0.0.1, http://localhost, https://)."
            ;;
    esac
}

fetch_asset() {
    local asset_name="$1"
    local dest="$2"

    case "$BASE_SCHEME" in
        file)
            local src="${BASE_FILE_DIR}/${asset_name}"
            [ -f "$src" ] || die "Asset not found: ${src}"
            cp "$src" "$dest"
            ;;
        https)
            curl -fsSL --proto '=https' --tlsv1.2 "${BASE_URL}/${asset_name}" -o "$dest" \
                || die "Failed to download ${BASE_URL}/${asset_name}"
            ;;
        http-loopback)
            curl -fsS --proto '=http' "${BASE_URL}/${asset_name}" -o "$dest" \
                || die "Failed to download ${BASE_URL}/${asset_name}"
            ;;
        *)
            die "Internal error: unknown base scheme '${BASE_SCHEME}'."
            ;;
    esac
}

resolve_latest_tag() {
    local api_url="https://api.github.com/repos/${REPO_SLUG}/releases/latest"
    local resp tag
    resp="$(curl -fsSL --proto '=https' --tlsv1.2 "$api_url")" \
        || die "Failed to query latest release metadata from ${api_url}"
    tag="$(printf '%s\n' "$resp" | awk '
        match($0, /"tag_name"[[:space:]]*:[[:space:]]*"[^"]*"/) {
            s = substr($0, RSTART, RLENGTH)
            sub(/^"tag_name"[[:space:]]*:[[:space:]]*"/, "", s)
            sub(/"$/, "", s)
            print s
            exit
        }
    ')"
    if [ -z "$tag" ]; then
        die "Could not parse tag_name from ${api_url}"
    fi
    RESOLVED_TAG="$tag"
}

validate_tag_safe() {
    case "$1" in
        ""|*/*|*\\*|*..*|*[[:space:]]*)
            die "Invalid release tag: '$1'"
            ;;
    esac
}

# Strictly look up an asset filename in SHA256SUMS.txt.
# Sets LOOKUP_HASH to the normalized lowercase 64-hex hash if found exactly once.
# Returns 0 if found, 1 if not found. Calls die() on malformed, traversal, or duplicate entries.
LOOKUP_HASH=""
lookup_checksum_strict() {
    local sums_file="$1"
    local target="$2"
    local line hash raw_name norm_name match_count match_hash

    LOOKUP_HASH=""
    match_count=0
    match_hash=""

    while IFS= read -r line || [ -n "$line" ]; do
        line="$(printf '%s' "$line" | tr -d '\r')"
        # Skip empty lines and comments
        case "$line" in
            ""|\#*) continue ;;
        esac

        if ! printf '%s\n' "$line" | grep -Eq '^[0-9a-fA-F]{64}[[:space:]][[:space:]\*]?[^[:space:]].*$'; then
            die "Malformed line in SHA256SUMS.txt: ${line}"
        fi

        hash="$(printf '%s' "$line" | sed -E 's/^([0-9a-fA-F]{64}).*$/\1/' | tr '[:upper:]' '[:lower:]')"
        raw_name="$(printf '%s' "$line" | sed -E 's/^[0-9a-fA-F]{64}[[:space:]][[:space:]\*]?//')"

        # Normalize leading ./ only
        norm_name="${raw_name#./}"

        # Reject traversal or path separators
        case "$norm_name" in
            ""|..|*/*|*\\*|*..*)
                die "Unsafe filename in SHA256SUMS.txt: ${raw_name}"
                ;;
        esac

        if [ "$norm_name" = "$target" ]; then
            match_count=$((match_count + 1))
            if [ "$match_count" -gt 1 ]; then
                die "Duplicate or conflicting checksum entry for '${target}' in SHA256SUMS.txt."
            fi
            match_hash="$hash"
        fi
    done < "$sums_file"

    if [ "$match_count" -eq 1 ]; then
        LOOKUP_HASH="$match_hash"
        return 0
    fi
    return 1
}

verify_sha256_file() {
    local asset_name="$1"
    local expected_hash="$2"
    local verify_file="${STAGING_DIR}/verify.sha256"

    if ! printf '%s\n' "$expected_hash" | grep -Eq '^[0-9a-f]{64}$'; then
        die "Invalid SHA-256 hash format for ${asset_name}."
    fi

    printf '%s  %s\n' "$expected_hash" "$asset_name" > "$verify_file"

    if [ "$SHA256_TOOL" = "sha256sum" ]; then
        (cd "$STAGING_DIR" && sha256sum -c "verify.sha256" >/dev/null) \
            || die "SHA-256 checksum verification failed for ${asset_name}."
    else
        (cd "$STAGING_DIR" && shasum -a 256 -c "verify.sha256" >/dev/null) \
            || die "SHA-256 checksum verification failed for ${asset_name}."
    fi
    rm -f "$verify_file"
}

file_has_nul_byte() {
    local f="$1"
    local tmp="${f}.nonul"
    tr -d '\0' < "$f" > "$tmp" || { rm -f "$tmp"; return 0; }
    if cmp -s "$f" "$tmp"; then
        rm -f "$tmp"
        return 1
    fi
    rm -f "$tmp"
    return 0
}

run_json_canary_awk() {
    # Strict single-document RFC 8259 recursive-descent JSON parser in POSIX awk (zero Python).
    # Rejects malformed JSON, trailing garbage, invalid escapes, lone surrogates, invalid RFC 3629
    # UTF-8 byte sequences, duplicate keys (including Unicode-escaped duplicates like
    # "permission\u0044ecision"), and conflicting decisions.
    # Mode "self-test": outputs "OK" iff input is a single JSON object with top-level boolean "ok": true.
    # Mode "decision": outputs lowercase decision ("allow"|"deny"|"block") iff input is a single JSON
    #   object with consistent string decision across top-level "decision", "permissionDecision", and
    #   depth-2 "hookSpecificOutput"."permissionDecision".
    local mode="$1"
    LC_ALL=C awk -v mode="$mode" '
        function skip_ws() {
            while (i <= n && substr(s, i, 1) ~ /[ \t\r\n]/) i++
        }
        function hex_val(ch,    idx) {
            idx = index("0123456789abcdef", tolower(ch))
            return (idx > 0) ? (idx - 1) : -1
        }
        function parse_hex4(    k, hv, acc) {
            if (i + 3 > n) { err = 1; return -1 }
            acc = 0
            for (k = 0; k < 4; k++) {
                hv = hex_val(substr(s, i + k, 1))
                if (hv < 0) { err = 1; return -1 }
                acc = acc * 16 + hv
            }
            i += 4
            return acc
        }
        function encode_cp(cp,    b1, b2, b3, b4) {
            if (cp == 0) return "\0010"
            if (cp == 1) return "\0011"
            if (cp < 128) return sprintf("%c", cp)
            if (cp < 2048) {
                b1 = 192 + int(cp / 64)
                b2 = 128 + (cp % 64)
                return sprintf("%c%c", b1, b2)
            }
            if (cp < 65536) {
                b1 = 224 + int(cp / 4096)
                b2 = 128 + (int(cp / 64) % 64)
                b3 = 128 + (cp % 64)
                return sprintf("%c%c%c", b1, b2, b3)
            }
            b1 = 240 + int(cp / 262144)
            b2 = 128 + (int(cp / 4096) % 64)
            b3 = 128 + (int(cp / 64) % 64)
            b4 = 128 + (cp % 64)
            return sprintf("%c%c%c%c", b1, b2, b3, b4)
        }
        function parse_string(    ch, esc, cp, lo, out, b1, b2, b3, b4) {
            if (i > n || substr(s, i, 1) != "\"") { err = 1; return "" }
            i++
            out = ""
            while (i <= n) {
                ch = substr(s, i, 1)
                if (ch == "\"") {
                    i++
                    str_val = out
                    return out
                }
                if (ch == "\\") {
                    i++
                    if (i > n) { err = 1; return "" }
                    esc = substr(s, i, 1)
                    i++
                    if (esc == "\"") out = out "\""
                    else if (esc == "\\") out = out "\\"
                    else if (esc == "/") out = out "/"
                    else if (esc == "b") out = out "\b"
                    else if (esc == "f") out = out "\f"
                    else if (esc == "n") out = out "\n"
                    else if (esc == "r") out = out "\r"
                    else if (esc == "t") out = out "\t"
                    else if (esc == "u") {
                        cp = parse_hex4()
                        if (err) return ""
                        if (cp >= 55296 && cp <= 56319) {
                            if (i + 1 > n || substr(s, i, 2) != "\\u") { err = 1; return "" }
                            i += 2
                            lo = parse_hex4()
                            if (err || lo < 56320 || lo > 57343) { err = 1; return "" }
                            cp = 65536 + (cp - 55296) * 1024 + (lo - 56320)
                        } else if (cp >= 56320 && cp <= 57343) {
                            err = 1; return ""
                        }
                        out = out encode_cp(cp)
                    } else {
                        err = 1; return ""
                    }
                    continue
                }
                b1 = ord[ch] + 0
                if (b1 < 32) { err = 1; return "" }
                if (b1 <= 127) {
                    out = out ch
                    i++
                } else if (b1 >= 194 && b1 <= 223) {
                    if (i + 1 > n) { err = 1; return "" }
                    b2 = ord[substr(s, i + 1, 1)] + 0
                    if (b2 < 128 || b2 > 191) { err = 1; return "" }
                    out = out substr(s, i, 2)
                    i += 2
                } else if (b1 >= 224 && b1 <= 239) {
                    if (i + 2 > n) { err = 1; return "" }
                    b2 = ord[substr(s, i + 1, 1)] + 0
                    b3 = ord[substr(s, i + 2, 1)] + 0
                    if (b3 < 128 || b3 > 191) { err = 1; return "" }
                    if (b1 == 224) {
                        if (b2 < 160 || b2 > 191) { err = 1; return "" }
                    } else if (b1 == 237) {
                        if (b2 < 128 || b2 > 159) { err = 1; return "" }
                    } else {
                        if (b2 < 128 || b2 > 191) { err = 1; return "" }
                    }
                    out = out substr(s, i, 3)
                    i += 3
                } else if (b1 >= 240 && b1 <= 244) {
                    if (i + 3 > n) { err = 1; return "" }
                    b2 = ord[substr(s, i + 1, 1)] + 0
                    b3 = ord[substr(s, i + 2, 1)] + 0
                    b4 = ord[substr(s, i + 3, 1)] + 0
                    if (b3 < 128 || b3 > 191 || b4 < 128 || b4 > 191) { err = 1; return "" }
                    if (b1 == 240) {
                        if (b2 < 144 || b2 > 191) { err = 1; return "" }
                    } else if (b1 == 244) {
                        if (b2 < 128 || b2 > 143) { err = 1; return "" }
                    } else {
                        if (b2 < 128 || b2 > 191) { err = 1; return "" }
                    }
                    out = out substr(s, i, 4)
                    i += 4
                } else {
                    err = 1
                    return ""
                }
            }
            err = 1
            return ""
        }
        function parse_number(    ch, has_digits) {
            if (i <= n && substr(s, i, 1) == "-") i++
            if (i > n) { err = 1; return }
            ch = substr(s, i, 1)
            if (ch == "0") {
                i++
            } else if (ch ~ /[1-9]/) {
                i++
                while (i <= n && substr(s, i, 1) ~ /[0-9]/) i++
            } else {
                err = 1; return
            }
            if (i <= n && substr(s, i, 1) == ".") {
                i++
                has_digits = 0
                while (i <= n && substr(s, i, 1) ~ /[0-9]/) { has_digits = 1; i++ }
                if (!has_digits) { err = 1; return }
            }
            if (i <= n && substr(s, i, 1) ~ /[eE]/) {
                i++
                if (i <= n && substr(s, i, 1) ~ /[+-]/) i++
                has_digits = 0
                while (i <= n && substr(s, i, 1) ~ /[0-9]/) { has_digits = 1; i++ }
                if (!has_digits) { err = 1; return }
            }
        }
        function parse_array(arr_depth,    ch) {
            if (arr_depth > 64) { err = 1; return }
            if (i > n || substr(s, i, 1) != "[") { err = 1; return }
            i++
            skip_ws()
            if (i <= n && substr(s, i, 1) == "]") { i++; return }
            while (1) {
                parse_value(arr_depth, "", "")
                if (err) return
                skip_ws()
                if (i > n) { err = 1; return }
                ch = substr(s, i, 1)
                if (ch == ",") {
                    i++
                    skip_ws()
                    continue
                }
                if (ch == "]") {
                    i++
                    return
                }
                err = 1
                return
            }
        }
        function parse_object(obj_depth, parent_key,    oid, k, ch, is_target, lv) {
            if (obj_depth > 64) { err = 1; return }
            if (i > n || substr(s, i, 1) != "{") { err = 1; return }
            i++
            skip_ws()
            if (i <= n && substr(s, i, 1) == "}") { i++; return }
            oid = ++next_oid
            while (1) {
                if (i > n || substr(s, i, 1) != "\"") { err = 1; return }
                k = parse_string()
                if (err) return
                if ((oid SUBSEP k) in seen_keys) { err = 1; return }
                seen_keys[oid SUBSEP k] = 1
                skip_ws()
                if (i > n || substr(s, i, 1) != ":") { err = 1; return }
                i++
                skip_ws()
                parse_value(obj_depth, parent_key, k)
                if (err) return

                if (mode == "self-test" && obj_depth == 1 && k == "ok") {
                    ok_found = 1
                    ok_val = (val_kind == "bool" && val_prim == "true") ? "TRUE" : "FALSE"
                } else if (mode == "decision") {
                    is_target = (obj_depth == 1 && (k == "decision" || k == "permissionDecision")) || (obj_depth == 2 && parent_key == "hookSpecificOutput" && k == "permissionDecision")
                    if (is_target) {
                        if (val_kind != "string") {
                            dec_conflict = 1
                        } else {
                            lv = tolower(val_prim)
                            gsub(/^[ \t\r\n]+|[ \t\r\n]+$/, "", lv)
                            if (lv == "") {
                                dec_conflict = 1
                            } else if (dec_count == 0) {
                                dec_val = lv
                            } else if (dec_val != lv) {
                                dec_conflict = 1
                            }
                            dec_count++
                        }
                    }
                }

                skip_ws()
                if (i > n) { err = 1; return }
                ch = substr(s, i, 1)
                if (ch == ",") {
                    i++
                    skip_ws()
                    continue
                }
                if (ch == "}") {
                    i++
                    return
                }
                err = 1
                return
            }
        }
        function parse_value(cur_depth, parent_key, field_key,    ch) {
            if (i > n) { err = 1; return }
            ch = substr(s, i, 1)
            if (ch == "{") {
                parse_object(cur_depth + 1, field_key)
                val_kind = "object"
                val_prim = ""
                return
            }
            if (ch == "[") {
                parse_array(cur_depth + 1)
                val_kind = "array"
                val_prim = ""
                return
            }
            if (ch == "\"") {
                parse_string()
                val_kind = "string"
                val_prim = str_val
                return
            }
            if (ch == "t") {
                if (substr(s, i, 4) == "true") {
                    i += 4
                    val_kind = "bool"
                    val_prim = "true"
                    return
                }
                err = 1; return
            }
            if (ch == "f") {
                if (substr(s, i, 5) == "false") {
                    i += 5
                    val_kind = "bool"
                    val_prim = "false"
                    return
                }
                err = 1; return
            }
            if (ch == "n") {
                if (substr(s, i, 4) == "null") {
                    i += 4
                    val_kind = "null"
                    val_prim = "null"
                    return
                }
                err = 1; return
            }
            if (ch == "-" || ch ~ /[0-9]/) {
                parse_number()
                val_kind = "number"
                val_prim = ""
                return
            }
            err = 1
        }
        BEGIN {
            ORS = ""
            buf = ""
            saw = 0
            for (b = 1; b < 256; b++) {
                ord[sprintf("%c", b)] = b
            }
        }
        {
            buf = (saw ? buf "\n" $0 : $0)
            saw = 1
        }
        END {
            if (!saw) { print "INVALID"; exit 0 }
            s = buf
            n = length(s)
            i = 1
            err = 0
            next_oid = 0
            ok_found = 0
            ok_val = ""
            dec_count = 0
            dec_val = ""
            dec_conflict = 0
            skip_ws()
            if (i > n || substr(s, i, 1) != "{") { print "INVALID"; exit 0 }
            parse_object(1, "")
            if (err) { print "INVALID"; exit 0 }
            skip_ws()
            if (i <= n) { print "INVALID"; exit 0 }
            if (mode == "self-test") {
                print (ok_found && ok_val == "TRUE") ? "OK" : "FAIL"
            } else {
                if (dec_conflict || dec_count == 0) {
                    print "INVALID"
                } else {
                    print dec_val
                }
            }
        }
    '
}

parse_json_canary_file() {
    local mode="$1"
    local file_path="$2"
    if [ ! -f "$file_path" ]; then
        printf 'INVALID'
        return 0
    fi
    if file_has_nul_byte "$file_path"; then
        printf 'INVALID'
        return 0
    fi
    run_json_canary_awk "$mode" < "$file_path"
}

parse_json_canary() {
    local mode="$1"
    local input="$2"
    printf '%s' "$input" | run_json_canary_awk "$mode"
}

is_self_test_ok_json_file() {
    [ "$(parse_json_canary_file "self-test" "$1")" = "OK" ]
}

is_deny_json_file() {
    local dec
    dec="$(parse_json_canary_file "decision" "$1")"
    [ "$dec" = "deny" ] || [ "$dec" = "block" ]
}

is_allow_json_file() {
    [ "$(parse_json_canary_file "decision" "$1")" = "allow" ]
}

is_self_test_ok_json() {
    [ "$(parse_json_canary "self-test" "$1")" = "OK" ]
}

is_deny_json() {
    local dec
    dec="$(parse_json_canary "decision" "$1")"
    [ "$dec" = "deny" ] || [ "$dec" = "block" ]
}

is_allow_json() {
    [ "$(parse_json_canary "decision" "$1")" = "allow" ]
}

run_canary() {
    local bin="$1"
    local benign_payload secret_token secret_payload
    local self_test_file="${STAGING_DIR}/canary_self_test.out"
    local benign_file="${STAGING_DIR}/canary_benign.out"
    local secret_file="${STAGING_DIR}/canary_secret.out"
    local benign_rc secret_rc

    chmod +x "$bin" || die "Failed to mark staged binary executable: ${bin}"

    # Step 1: self-test --json must exit 0 and emit a strict NUL-free RFC 8259 JSON object with top-level boolean ok=true
    "$bin" self-test --json > "$self_test_file" \
        || die "Pre-activation canary failed: 'self-test --json' exited non-zero."
    if ! is_self_test_ok_json_file "$self_test_file"; then
        die "Pre-activation canary failed: 'self-test --json' did not report top-level boolean ok=true."
    fi

    # Step 2: benign safety hook probe on production route 'hooks safety'
    # Must exit 0 AND return explicit structured allow JSON (captured to file so NUL bytes are never stripped).
    benign_payload='{"tool_name":"run_command","tool_input":{"CommandLine":"git status"}}'
    set +e
    printf '%s' "$benign_payload" | "$bin" hooks safety > "$benign_file" 2>/dev/null
    benign_rc=$?
    set -e

    if [ "$benign_rc" -ne 0 ]; then
        die "Pre-activation canary failed: benign 'hooks safety' exited with code ${benign_rc}."
    fi
    if ! is_allow_json_file "$benign_file"; then
        die "Pre-activation canary failed: benign 'hooks safety' did not return explicit allow JSON."
    fi

    # Step 3: secret-leak probe on production route 'hooks safety'
    # Dynamically assemble canary token so no literal token exists in install.sh.
    # Must exit 0 AND return explicit structured deny/block JSON (never treat crashes as denials).
    secret_token="$(printf 'sk-%s-%s' 'ant-canary' '00000000000000000000000000000000')"
    secret_payload="$(printf '{"tool_name":"run_command","tool_input":{"CommandLine":"echo %s"}}' "$secret_token")"

    set +e
    printf '%s' "$secret_payload" | "$bin" hooks safety > "$secret_file" 2>/dev/null
    secret_rc=$?
    set -e

    if [ "$secret_rc" -ne 0 ]; then
        die "Pre-activation canary failed: secret-leak 'hooks safety' exited with code ${secret_rc} instead of structured deny JSON."
    fi
    if ! is_deny_json_file "$secret_file"; then
        die "Pre-activation canary failed: secret-leak 'hooks safety' did not emit structured deny/block JSON."
    fi
}

validate_tarball_safe() {
    local tarball="$1"
    local list_out verbose_out entry

    list_out="$(tar -tzf "$tarball")" || die "Failed to read plugin tarball listing."
    verbose_out="$(tar -tvzf "$tarball")" || die "Failed to read plugin tarball metadata."

    # Check paths via tar -tzf
    while IFS= read -r entry || [ -n "$entry" ]; do
        entry="$(printf '%s' "$entry" | tr -d '\r')"
        case "$entry" in
            "") continue ;;
            /*|*\\*)
                die "Refusing plugin tarball with unsafe path: ${entry}"
                ;;
            ..|../*|*/../*|*/..)
                die "Refusing plugin tarball with path traversal: ${entry}"
                ;;
        esac
    done <<< "$list_out"

    # Reject symlinks, hardlinks, device nodes, FIFOs via tar -tvzf
    while IFS= read -r entry || [ -n "$entry" ]; do
        case "$entry" in
            l*|h*|c*|b*|p*|s*)
                die "Refusing plugin tarball with disallowed entry type: ${entry}"
                ;;
        esac
    done <<< "$verbose_out"
}

PLUGIN_SRC_ROOT=""

validate_plugin_subtree_safe() {
    local item target
    if [ -L "$PLUGIN_DIR" ]; then
        die "Refusing to sync plugin assets into symlinked plugin directory: ${PLUGIN_DIR}"
    fi
    if [ -e "$PLUGIN_DIR" ] && [ ! -d "$PLUGIN_DIR" ]; then
        die "Refusing to sync plugin assets: destination exists and is not a directory: ${PLUGIN_DIR}"
    fi
    if [ ! -d "$PLUGIN_DIR" ]; then
        return 0
    fi
    for item in hooks.json plugin.json; do
        target="${PLUGIN_DIR}/${item}"
        if [ -L "$target" ]; then
            die "Refusing to sync plugin file through symlink: ${target}"
        fi
        if [ -d "$target" ]; then
            die "Refusing to sync plugin file over directory: ${target}"
        fi
    done
    for item in pcp skills rules; do
        target="${PLUGIN_DIR}/${item}"
        if [ -L "$target" ]; then
            die "Refusing to sync plugin directory through symlink: ${target}"
        fi
        if [ -e "$target" ] && [ ! -d "$target" ]; then
            die "Refusing to sync plugin directory over non-directory: ${target}"
        fi
    done
    target="${PLUGIN_DIR}/rules/AGENTS.md"
    if [ -L "$target" ]; then
        die "Refusing to sync plugin file through symlink: ${target}"
    fi
    if [ -d "$target" ]; then
        die "Refusing to sync plugin file over directory: ${target}"
    fi
    # Reject any nested symlinks inside replaceable plugin subtrees (pcp, skills, rules).
    local nested_sym=""
    for item in pcp skills rules; do
        if [ -d "${PLUGIN_DIR}/${item}" ]; then
            nested_sym="$(find "${PLUGIN_DIR}/${item}" -type l 2>/dev/null | head -n 1 || true)"
            if [ -n "$nested_sym" ]; then
                die "Refusing plugin destination containing nested symlink: ${nested_sym}"
            fi
        fi
    done
}

plugin_root_has_syncable_assets() {
    local root="$1"
    [ -f "${root}/hooks.json" ] || [ -f "${root}/plugin.json" ] \
        || [ -d "${root}/pcp" ] || [ -d "${root}/skills" ] \
        || [ -f "${root}/rules/AGENTS.md" ]
}

prepare_plugin_bundle() {
    local tarball="$1"
    local extract_dir="${STAGING_DIR}/plugin_extract"
    local src_root=""
    local child_count child entry

    PLUGIN_SRC_ROOT=""
    validate_tarball_safe "$tarball"
    rm -rf "$extract_dir"
    mkdir -p "$extract_dir"
    tar -xzf "$tarball" -C "$extract_dir" || die "Failed to extract plugin bundle tarball."

    # Support files either at archive root or nested in a single top-level directory
    if plugin_root_has_syncable_assets "$extract_dir"; then
        src_root="$extract_dir"
    else
        child_count=0
        child=""
        for entry in "$extract_dir"/*; do
            [ -e "$entry" ] || continue
            child_count=$((child_count + 1))
            child="$entry"
        done
        if [ "$child_count" -eq 1 ] && [ -d "$child" ] && plugin_root_has_syncable_assets "$child"; then
            src_root="$child"
        fi
    fi

    if [ -z "$src_root" ]; then
        die "Plugin bundle tarball does not contain any expected assets (hooks.json, plugin.json, pcp, skills, rules/AGENTS.md)."
    fi
    PLUGIN_SRC_ROOT="$src_root"
}

stamp_installed_hooks_json_python() {
    bare_only=0
    if [ "${1:-}" = "--bare-only" ]; then
        bare_only=1
        shift
    fi
    hooks_json="$1"
    py_path="${2:-}"
    if [ ! -f "$hooks_json" ]; then
        return 0
    fi
    if [ -z "$py_path" ]; then
        if command -v discover_python_interpreters >/dev/null 2>&1; then
            py_path="$(discover_python_interpreters | { IFS= read -r first && printf '%s' "$first"; } || true)"
        elif command -v python3 >/dev/null 2>&1; then
            py_path="$(command -v python3)"
        elif command -v python >/dev/null 2>&1; then
            py_path="$(command -v python)"
        fi
    fi
    if [ -z "$py_path" ]; then
        return 0
    fi
    "$py_path" -B -c '
import json, os, re, shlex, sys, tempfile

hooks_path = sys.argv[1]
py_exe = sys.argv[2]
bare_only = sys.argv[3] == "1"
if len(py_exe) >= 2 and py_exe[0] == py_exe[-1] and py_exe[0] in ("\"", "\x27"):
    py_exe = py_exe[1:-1]
quoted_py = shlex.quote(py_exe) if any(ch.isspace() for ch in py_exe) else py_exe
py_re = re.compile(r"^python(\d+(\.\d+)*)?(\.exe)?$", re.IGNORECASE)

def rewrite_cmd(cmd):
    if not isinstance(cmd, str) or not cmd.strip():
        return cmd
    lead_len = len(cmd) - len(cmd.lstrip())
    lead_ws = cmd[:lead_len]
    trimmed = cmd[lead_len:]
    if trimmed[0] in ("\"", "\x27"):
        q = trimmed[0]
        close = trimmed.find(q, 1)
        if close < 0:
            return cmd
        exe_tok = trimmed[1:close]
        rest = trimmed[close + 1:]
    else:
        m = re.match(r"^(\S+)(.*)$", trimmed, re.DOTALL)
        if not m:
            return cmd
        exe_tok, rest = m.group(1), m.group(2)
    if not rest or not rest[0].isspace():
        return cmd
    if bare_only and ("/" in exe_tok or "\\" in exe_tok):
        return cmd
    leaf = os.path.basename(exe_tok.replace("\\", "/"))
    if not py_re.fullmatch(leaf):
        return cmd
    return lead_ws + quoted_py + rest

changed = False
def walk(node):
    global changed
    if isinstance(node, list):
        for item in node:
            walk(item)
    elif isinstance(node, dict):
        for k, v in list(node.items()):
            if k == "command" and isinstance(v, str):
                nv = rewrite_cmd(v)
                if nv != v:
                    node[k] = nv
                    changed = True
            else:
                walk(v)

with open(hooks_path, "r", encoding="utf-8") as fh:
    data = json.load(fh)
walk(data)
if not changed:
    raise SystemExit(0)
parent = os.path.dirname(os.path.abspath(hooks_path))
fd, tmp = tempfile.mkstemp(prefix=".hooks.json.", suffix=".tmp", dir=parent)
try:
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, hooks_path)
finally:
    if os.path.exists(tmp):
        os.unlink(tmp)
' "$hooks_json" "$py_path" "$bare_only"
}

sync_plugin_assets() {
    local src_root="$1"
    local item

    if [ -z "$src_root" ] || [ ! -d "$src_root" ]; then
        die "Internal error: plugin source root is not prepared."
    fi

    validate_plugin_subtree_safe
    PLUGIN_MUTATED=1

    mkdir -p "$PLUGIN_DIR"

    for item in hooks.json plugin.json; do
        if [ -f "${src_root}/${item}" ]; then
            rm -f "${PLUGIN_DIR}/${item}"
            cp -f "${src_root}/${item}" "${PLUGIN_DIR}/${item}" \
                || die "Failed to sync plugin file: ${item}"
        fi
    done
    if [ -f "${src_root}/hooks.json" ] && [ -f "${PLUGIN_DIR}/hooks.json" ]; then
        stamp_installed_hooks_json_python "${PLUGIN_DIR}/hooks.json" \
            || die "Failed to stamp absolute Python path into ${PLUGIN_DIR}/hooks.json"
    fi

    for item in pcp skills; do
        if [ -d "${src_root}/${item}" ]; then
            rm -rf "${PLUGIN_DIR:?}/${item}"
            cp -Rp "${src_root}/${item}" "${PLUGIN_DIR}/${item}" \
                || die "Failed to sync plugin directory: ${item}"
        fi
    done

    if [ -f "${src_root}/rules/AGENTS.md" ]; then
        if [ -L "${PLUGIN_DIR}/rules" ]; then
            die "Refusing to sync plugin assets into symlinked directory: ${PLUGIN_DIR}/rules"
        fi
        mkdir -p "${PLUGIN_DIR}/rules"
        rm -f "${PLUGIN_DIR}/rules/AGENTS.md"
        cp -f "${src_root}/rules/AGENTS.md" "${PLUGIN_DIR}/rules/AGENTS.md" \
            || die "Failed to sync plugin file: rules/AGENTS.md"
    fi
}

validate_prev_dir_safe() {
    if [ -L "$PREV_DIR" ] || { [ -e "$PREV_DIR" ] && [ ! -d "$PREV_DIR" ]; }; then
        die "Refusing to rotate rollback snapshot path: '${PREV_DIR}' exists and is not a real directory."
    fi
}

compute_sha256_value() {
    local file_path="$1"
    if [ -z "${SHA256_TOOL:-}" ]; then
        if command -v sha256sum >/dev/null 2>&1; then
            SHA256_TOOL="sha256sum"
        elif command -v shasum >/dev/null 2>&1; then
            SHA256_TOOL="shasum"
        else
            return 1
        fi
    fi
    if [ "$SHA256_TOOL" = "sha256sum" ]; then
        sha256sum "$file_path" | awk '{print tolower($1)}'
    else
        shasum -a 256 "$file_path" | awk '{print tolower($1)}'
    fi
}

validate_symlink_not_in_prev() {
    local link_path="$1"
    if [ ! -L "$link_path" ]; then
        return 0
    fi
    if path_traverses_dir "$link_path" "$PREV_DIR"; then
        die "Refusing installation: symlink '${link_path}' traverses or targets rollback snapshot directory '${PREV_DIR}'."
    fi
}

replace_symlink_atomic() {
    local target="$1"
    local dest="$2"
    local tmp="${dest}.tmp.$$"
    rm -f "$tmp"
    ln -s -- "$target" "$tmp" || return 1
    if [ -d "$dest" ]; then
        rm -f "$tmp"
        return 1
    fi
    mv -f "$tmp" "$dest" || { rm -f "$tmp"; return 1; }
}

snapshot_prev_known_good() {
    local include_plugin="${1:-0}"
    local prev_new="${STAGING_DIR}/prev_new"
    local prev_old="${STAGING_DIR}/prev_old"
    local native_bin="${INSTALL_DIR}/fractalpus-native"
    local alias_bin="${INSTALL_DIR}/fractalpus"

    validate_prev_dir_safe
    if [ -d "$native_bin" ]; then
        die "Refusing installation: binary path '${native_bin}' resolves to a directory."
    fi
    if [ -d "$alias_bin" ]; then
        die "Refusing installation: alias path '${alias_bin}' resolves to a directory."
    fi
    validate_symlink_not_in_prev "$native_bin"
    validate_symlink_not_in_prev "$alias_bin"
    if [ "$include_plugin" -eq 1 ]; then
        validate_plugin_subtree_safe
    fi

    mkdir -p "$prev_new"
    HAD_PREV_BIN=0
    HAD_PREV_BIN_TYPE="none"
    HAD_PREV_BIN_TARGET=""
    HAD_PREV_BIN_SHA=""
    HAD_PREV_BIN_REFERENT_SHA=""
    HAD_PREV_ALIAS_TYPE="none"
    HAD_PREV_ALIAS_TARGET=""
    HAD_PREV_ALIAS_SHA=""
    HAD_PREV_ALIAS_REFERENT_SHA=""
    HAD_PREV_PLUGIN=0

    if [ -L "$native_bin" ]; then
        HAD_PREV_BIN_TARGET="$(readlink "$native_bin")" \
            || die "Failed to read existing native binary symlink target."
        printf '%s' "$HAD_PREV_BIN_TARGET" > "${prev_new}/fractalpus-native.symlink_target" \
            || die "Failed to record existing native binary symlink target in .prev_known_good."
        if [ -f "$native_bin" ]; then
            HAD_PREV_BIN_REFERENT_SHA="$(compute_sha256_value "$native_bin")" \
                || die "Failed to compute pre-mutation referent SHA-256 for '${native_bin}'."
        fi
        HAD_PREV_BIN_TYPE="symlink"
        HAD_PREV_BIN=1
    elif [ -f "$native_bin" ]; then
        cp -p "$native_bin" "${prev_new}/fractalpus-native" \
            || die "Failed to snapshot existing binary into .prev_known_good."
        HAD_PREV_BIN_SHA="$(compute_sha256_value "${prev_new}/fractalpus-native")" \
            || die "Failed to compute SHA-256 for snapshotted binary."
        HAD_PREV_BIN_TYPE="file"
        HAD_PREV_BIN=1
    fi

    if [ -L "$alias_bin" ]; then
        HAD_PREV_ALIAS_TARGET="$(readlink "$alias_bin")" \
            || die "Failed to read existing alias symlink target."
        printf '%s' "$HAD_PREV_ALIAS_TARGET" > "${prev_new}/fractalpus.symlink_target" \
            || die "Failed to record existing alias symlink target in .prev_known_good."
        if [ -f "$alias_bin" ]; then
            HAD_PREV_ALIAS_REFERENT_SHA="$(compute_sha256_value "$alias_bin")" \
                || die "Failed to compute pre-mutation referent SHA-256 for '${alias_bin}'."
        fi
        HAD_PREV_ALIAS_TYPE="symlink"
    elif [ -f "$alias_bin" ]; then
        cp -p "$alias_bin" "${prev_new}/fractalpus" \
            || die "Failed to snapshot existing legacy binary alias into .prev_known_good."
        HAD_PREV_ALIAS_SHA="$(compute_sha256_value "${prev_new}/fractalpus")" \
            || die "Failed to compute SHA-256 for snapshotted alias."
        HAD_PREV_ALIAS_TYPE="file"
    fi

    if [ "$include_plugin" -eq 1 ]; then
        if [ -L "$PLUGIN_DIR" ]; then
            die "Refusing to snapshot symlinked plugin directory: ${PLUGIN_DIR}"
        fi
        if [ -e "$PLUGIN_DIR" ] && [ ! -d "$PLUGIN_DIR" ]; then
            die "Refusing to snapshot non-directory plugin path: ${PLUGIN_DIR}"
        fi
        if [ -d "$PLUGIN_DIR" ]; then
            cp -Rp "$PLUGIN_DIR" "${prev_new}/plugin" \
                || die "Failed to snapshot existing plugin directory into .prev_known_good."
            HAD_PREV_PLUGIN=1
        fi
    fi

    if [ -d "$PREV_DIR" ]; then
        mv "$PREV_DIR" "$prev_old" \
            || die "Failed to rotate existing .prev_known_good directory."
    fi

    if ! mv "$prev_new" "$PREV_DIR"; then
        if [ -d "$prev_old" ]; then
            mv "$prev_old" "$PREV_DIR" || true
        fi
        die "Failed to commit .prev_known_good snapshot."
    fi
}

alias_target_depends_on_native() {
    local target="$1"
    local native_bin="$2"
    local resolved_target=""
    case "$target" in
        /*)
            resolved_target="$(canonicalize_parent_preserve_leaf "$target")"
            ;;
        *)
            resolved_target="$(canonicalize_parent_preserve_leaf "${INSTALL_DIR}/${target}")"
            ;;
    esac
    if [ "$resolved_target" = "$native_bin" ] || [ "$target" = "fractalpus-native" ] || [ "$target" = "./fractalpus-native" ]; then
        return 0
    fi
    if [ -e "$native_bin" ] && [ -e "$resolved_target" ] && [ "$resolved_target" -ef "$native_bin" ]; then
        return 0
    fi
    return 1
}

restore_regular_file_verified() {
    local snap_file="$1"
    local dest_file="$2"
    local expected_sha="$3"
    local label="$4"
    local snap_sha="" target_sha="" stage_file="" stage_sha="" dest_sha=""

    if [ ! -f "$snap_file" ]; then
        printf 'Rollback error: snapshot %s missing at %s.\n' "$label" "$snap_file" >&2
        return 1
    fi
    snap_sha="$(compute_sha256_value "$snap_file" 2>/dev/null || true)"
    if [ -z "$snap_sha" ]; then
        printf 'Rollback error: failed to compute SHA-256 for snapshot %s at %s.\n' "$label" "$snap_file" >&2
        return 1
    fi
    if [ -n "$expected_sha" ] && [ "$snap_sha" != "$expected_sha" ]; then
        printf 'Rollback error: snapshot %s %s SHA-256 changed since snapshot capture.\n' "$label" "$snap_file" >&2
        return 1
    fi
    target_sha="${expected_sha:-$snap_sha}"
    stage_file="${dest_file}.rollback.$$"
    rm -f "$stage_file" 2>/dev/null || true

    # Stage into sibling file and verify BOTH cmp and SHA-256 BEFORE publication.
    if ! mkdir -p "$(dirname "$dest_file")" \
        || ! cp -p "$snap_file" "$stage_file" \
        || ! cmp -s "$snap_file" "$stage_file"; then
        rm -f "$stage_file" 2>/dev/null || true
        printf 'Rollback error: staged %s failed pre-publication verification at %s.\n' "$label" "$stage_file" >&2
        return 1
    fi
    stage_sha="$(compute_sha256_value "$stage_file" 2>/dev/null || true)"
    if [ "$stage_sha" != "$target_sha" ]; then
        rm -f "$stage_file" 2>/dev/null || true
        printf 'Rollback error: staged %s SHA-256 mismatch before publication (%s != %s).\n' "$label" "$stage_sha" "$target_sha" >&2
        return 1
    fi

    # Publish atomically into destination.
    if ! mv -f "$stage_file" "$dest_file"; then
        rm -f "$stage_file" 2>/dev/null || true
        printf 'Rollback error: failed to publish restored %s to %s.\n' "$label" "$dest_file" >&2
        return 1
    fi

    # Post-publication verification: quarantine/remove destination on ANY failure and check cleanup.
    if [ ! -f "$dest_file" ] || [ -L "$dest_file" ] || ! cmp -s "$snap_file" "$dest_file"; then
        if ! rm -f "$dest_file" || [ -e "$dest_file" ] || [ -L "$dest_file" ]; then
            printf 'Rollback error: failed to quarantine/remove unverified %s at %s.\n' "$label" "$dest_file" >&2
        fi
        printf 'Rollback error: published %s failed post-publication comparison at %s; quarantined.\n' "$label" "$dest_file" >&2
        return 1
    fi
    dest_sha="$(compute_sha256_value "$dest_file" 2>/dev/null || true)"
    if [ "$dest_sha" != "$target_sha" ]; then
        if ! rm -f "$dest_file" || [ -e "$dest_file" ] || [ -L "$dest_file" ]; then
            printf 'Rollback error: failed to quarantine/remove SHA-mismatched %s at %s.\n' "$label" "$dest_file" >&2
        fi
        printf 'Rollback error: published %s failed post-publication SHA-256 verification at %s; quarantined.\n' "$label" "$dest_file" >&2
        return 1
    fi
    return 0
}

restore_from_prev() {
    set +e
    printf 'Rolling back to previous known-good state...\n' >&2
    local native_bin="${INSTALL_DIR}/fractalpus-native"
    local alias_bin="${INSTALL_DIR}/fractalpus"
    local rb_errors=0
    local native_restored_ok=0
    local native_link_created=0
    local alias_link_created=0
    local native_sym_target="" alias_sym_target="" actual_target="" actual_sha=""

    # Remove potentially failed alias first so it never points at a failed binary during rollback.
    if [ -e "$alias_bin" ] || [ -L "$alias_bin" ]; then
        if ! rm -f "$alias_bin" || [ -e "$alias_bin" ] || [ -L "$alias_bin" ]; then
            printf 'Rollback error: failed to remove mutated alias %s.\n' "$alias_bin" >&2
            rb_errors=$((rb_errors + 1))
        fi
    fi

    # Restore plugin first if mutated so no installation path depends on stale plugin state.
    if [ "${PLUGIN_MUTATED:-0}" -eq 1 ]; then
        if [ "$HAD_PREV_PLUGIN" -eq 1 ]; then
            if [ ! -d "${PREV_DIR}/plugin" ]; then
                printf 'Rollback error: snapshot plugin directory missing at %s/plugin.\n' "$PREV_DIR" >&2
                rb_errors=$((rb_errors + 1))
            elif ! rm -rf "$PLUGIN_DIR" || [ -e "$PLUGIN_DIR" ] || [ -L "$PLUGIN_DIR" ]; then
                printf 'Rollback error: failed to cleanly remove mutated plugin directory %s before restore.\n' "$PLUGIN_DIR" >&2
                rb_errors=$((rb_errors + 1))
            elif ! mkdir -p "$(dirname "$PLUGIN_DIR")" || ! cp -Rp "${PREV_DIR}/plugin" "$PLUGIN_DIR"; then
                printf 'Rollback error: failed to restore plugin directory %s from %s/plugin.\n' "$PLUGIN_DIR" "$PREV_DIR" >&2
                rb_errors=$((rb_errors + 1))
            fi
        elif [ "$HAD_PREV_PLUGIN" -eq 0 ] && [ -d "$PLUGIN_DIR" ] && [ ! -L "$PLUGIN_DIR" ]; then
            if ! rm -rf "$PLUGIN_DIR" || [ -e "$PLUGIN_DIR" ] || [ -L "$PLUGIN_DIR" ]; then
                printf 'Rollback error: failed to remove partially created plugin directory %s.\n' "$PLUGIN_DIR" >&2
                rb_errors=$((rb_errors + 1))
            fi
        fi
    fi

    # Phase A1: Restore regular-file entries and removals FIRST so symlink referents
    # (including reverse native -> regular-alias dependencies) exist with verified bytes
    # before any symlink creation or dereference.
    case "$HAD_PREV_BIN_TYPE" in
        file)
            if restore_regular_file_verified "${PREV_DIR}/fractalpus-native" "$native_bin" "${HAD_PREV_BIN_SHA:-}" "native binary"; then
                native_restored_ok=1
            else
                rb_errors=$((rb_errors + 1))
            fi
            ;;
        symlink)
            # Deferred to Phase A2.
            ;;
        none|*)
            if [ "$HAD_PREV_BIN" -eq 1 ]; then
                if restore_regular_file_verified "${PREV_DIR}/fractalpus-native" "$native_bin" "${HAD_PREV_BIN_SHA:-}" "native binary"; then
                    native_restored_ok=1
                else
                    rb_errors=$((rb_errors + 1))
                fi
            else
                if ! rm -f "$native_bin" || [ -e "$native_bin" ] || [ -L "$native_bin" ]; then
                    printf 'Rollback error: failed to remove failed fresh native binary %s.\n' "$native_bin" >&2
                    rb_errors=$((rb_errors + 1))
                else
                    native_restored_ok=1
                fi
            fi
            ;;
    esac

    case "$HAD_PREV_ALIAS_TYPE" in
        file)
            if ! restore_regular_file_verified "${PREV_DIR}/fractalpus" "$alias_bin" "${HAD_PREV_ALIAS_SHA:-}" "alias binary"; then
                rb_errors=$((rb_errors + 1))
            fi
            ;;
        symlink)
            # Deferred to Phase A2.
            ;;
        none|*)
            if [ -e "$alias_bin" ] || [ -L "$alias_bin" ]; then
                if ! rm -f "$alias_bin" || [ -e "$alias_bin" ] || [ -L "$alias_bin" ]; then
                    printf 'Rollback error: failed to remove failed fresh alias %s.\n' "$alias_bin" >&2
                    rb_errors=$((rb_errors + 1))
                fi
            fi
            ;;
    esac

    # Phase A2: Restore symlink entries and verify recorded symlink targets.
    if [ "$HAD_PREV_BIN_TYPE" = "symlink" ]; then
        mkdir -p "$INSTALL_DIR"
        native_sym_target="$HAD_PREV_BIN_TARGET"
        if [ -z "$native_sym_target" ] && [ -f "${PREV_DIR}/fractalpus-native.symlink_target" ]; then
            native_sym_target="$(cat "${PREV_DIR}/fractalpus-native.symlink_target")"
        fi
        if [ -z "$native_sym_target" ]; then
            printf 'Rollback error: missing recorded symlink target for %s.\n' "$native_bin" >&2
            rb_errors=$((rb_errors + 1))
        elif ! replace_symlink_atomic "$native_sym_target" "$native_bin"; then
            printf 'Rollback error: failed to restore native symlink %s -> %s.\n' "$native_bin" "$native_sym_target" >&2
            rb_errors=$((rb_errors + 1))
        else
            actual_target="$(readlink "$native_bin" 2>/dev/null || true)"
            if [ "$actual_target" != "$native_sym_target" ]; then
                if ! rm -f "$native_bin" || [ -e "$native_bin" ] || [ -L "$native_bin" ]; then
                    printf 'Rollback error: failed to remove target-mismatched native symlink %s.\n' "$native_bin" >&2
                fi
                printf 'Rollback error: restored native symlink target mismatch (%s != %s).\n' "$actual_target" "$native_sym_target" >&2
                rb_errors=$((rb_errors + 1))
            else
                native_link_created=1
            fi
        fi
    fi

    if [ "$HAD_PREV_ALIAS_TYPE" = "symlink" ]; then
        mkdir -p "$INSTALL_DIR"
        alias_sym_target="$HAD_PREV_ALIAS_TARGET"
        if [ -z "$alias_sym_target" ] && [ -f "${PREV_DIR}/fractalpus.symlink_target" ]; then
            alias_sym_target="$(cat "${PREV_DIR}/fractalpus.symlink_target")"
        fi
        if [ -z "$alias_sym_target" ]; then
            printf 'Rollback error: missing recorded symlink target for alias %s.\n' "$alias_bin" >&2
            rb_errors=$((rb_errors + 1))
        elif alias_target_depends_on_native "$alias_sym_target" "$native_bin" \
            && [ "$HAD_PREV_BIN_TYPE" != "symlink" ] && [ "$native_restored_ok" -ne 1 ]; then
            printf 'Rollback error: refusing to restore alias symlink %s -> %s because native binary restoration was not verified.\n' "$alias_bin" "$alias_sym_target" >&2
            rb_errors=$((rb_errors + 1))
        elif alias_target_depends_on_native "$alias_sym_target" "$native_bin" \
            && [ "$HAD_PREV_BIN_TYPE" = "symlink" ] && [ "$native_link_created" -ne 1 ]; then
            printf 'Rollback error: refusing to restore alias symlink %s -> %s because native symlink restoration failed.\n' "$alias_bin" "$alias_sym_target" >&2
            rb_errors=$((rb_errors + 1))
        elif alias_target_depends_on_native "$alias_sym_target" "$native_bin" \
            && [ "$HAD_PREV_BIN_TYPE" != "symlink" ] \
            && [ -n "${HAD_PREV_ALIAS_REFERENT_SHA:-}" ] \
            && [ "$(compute_sha256_value "$native_bin" 2>/dev/null || true)" != "$HAD_PREV_ALIAS_REFERENT_SHA" ]; then
            printf 'Rollback error: refusing to publish alias symlink %s -> %s because native referent SHA-256 does not match original.\n' "$alias_bin" "$alias_sym_target" >&2
            rb_errors=$((rb_errors + 1))
        elif ! replace_symlink_atomic "$alias_sym_target" "$alias_bin"; then
            printf 'Rollback error: failed to restore alias symlink %s -> %s.\n' "$alias_bin" "$alias_sym_target" >&2
            rb_errors=$((rb_errors + 1))
        else
            actual_target="$(readlink "$alias_bin" 2>/dev/null || true)"
            if [ "$actual_target" != "$alias_sym_target" ]; then
                if ! rm -f "$alias_bin" || [ -e "$alias_bin" ] || [ -L "$alias_bin" ]; then
                    printf 'Rollback error: failed to remove target-mismatched alias symlink %s.\n' "$alias_bin" >&2
                fi
                printf 'Rollback error: restored alias symlink target mismatch (%s != %s).\n' "$actual_target" "$alias_sym_target" >&2
                rb_errors=$((rb_errors + 1))
            else
                alias_link_created=1
            fi
        fi
    fi

    # Phase B: Verify restored symlink referent SHA-256 AFTER all regular-file and symlink
    # dependencies are in place; quarantine/remove any failing symlink and verify cleanup.
    if [ "$HAD_PREV_BIN_TYPE" = "symlink" ] && [ "$native_link_created" -eq 1 ]; then
        if [ -n "${HAD_PREV_BIN_REFERENT_SHA:-}" ]; then
            actual_sha="$(compute_sha256_value "$native_bin" 2>/dev/null || true)"
            if [ "$actual_sha" != "$HAD_PREV_BIN_REFERENT_SHA" ]; then
                if ! rm -f "$native_bin" || [ -e "$native_bin" ] || [ -L "$native_bin" ]; then
                    printf 'Rollback error: failed to quarantine/remove unverified native symlink %s.\n' "$native_bin" >&2
                fi
                if [ "$alias_link_created" -eq 1 ] && alias_target_depends_on_native "$alias_sym_target" "$native_bin"; then
                    if ! rm -f "$alias_bin" || [ -e "$alias_bin" ] || [ -L "$alias_bin" ]; then
                        printf 'Rollback error: failed to remove dependent alias symlink %s after native referent mismatch.\n' "$alias_bin" >&2
                    fi
                    alias_link_created=0
                fi
                printf 'Rollback error: restored native symlink referent SHA-256 mismatch; quarantined %s.\n' "$native_bin" >&2
                rb_errors=$((rb_errors + 1))
            else
                native_restored_ok=1
            fi
        else
            native_restored_ok=1
        fi
    fi

    if [ "$HAD_PREV_ALIAS_TYPE" = "symlink" ] && [ "$alias_link_created" -eq 1 ]; then
        if [ -n "${HAD_PREV_ALIAS_REFERENT_SHA:-}" ]; then
            actual_sha="$(compute_sha256_value "$alias_bin" 2>/dev/null || true)"
            if [ "$actual_sha" != "$HAD_PREV_ALIAS_REFERENT_SHA" ]; then
                if ! rm -f "$alias_bin" || [ -e "$alias_bin" ] || [ -L "$alias_bin" ]; then
                    printf 'Rollback error: failed to quarantine/remove unverified alias symlink %s.\n' "$alias_bin" >&2
                fi
                printf 'Rollback error: restored alias symlink referent SHA-256 mismatch; removed failed alias %s.\n' "$alias_bin" >&2
                rb_errors=$((rb_errors + 1))
            fi
        fi
    fi

    [ "$rb_errors" -eq 0 ]
}

flock_fd_nonblocking() {
    local fd_num="$1"
    local lock_file="$2"
    local rc=0

    if command -v flock >/dev/null 2>&1; then
        if flock -n "$fd_num"; then
            return 0
        fi
        return 1
    fi

    if command -v perl >/dev/null 2>&1; then
        set +e
        perl -e 'use Fcntl qw(:flock); open(my $fh, "+<&=", $ARGV[0]) or exit 2; flock($fh, LOCK_EX | LOCK_NB) or exit 1;' "$fd_num"
        rc=$?
        set -e
        if [ "$rc" -eq 0 ]; then
            return 0
        fi
        if [ "$rc" -eq 1 ]; then
            return 1
        fi
        die "OS-backed flock via perl failed on ${lock_file} (exit ${rc})."
    fi

    if command -v python3 >/dev/null 2>&1; then
        set +e
        python3 -c 'import errno, fcntl, sys
fd = int(sys.argv[1])
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError as exc:
    if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
        sys.exit(1)
    sys.exit(2)
' "$fd_num"
        rc=$?
        set -e
        if [ "$rc" -eq 0 ]; then
            return 0
        fi
        if [ "$rc" -eq 1 ]; then
            return 1
        fi
        die "OS-backed flock via python3 failed on ${lock_file} (exit ${rc})."
    fi

    die "Exclusive OS-backed file locking requires 'flock', 'perl', or 'python3'; refusing unlocked installation at ${lock_file}."
}

acquire_install_lock() {
    local lock_root="$1"
    local lock_root_real
    mkdir -p "$lock_root"
    lock_root_real="$(cd -P "$lock_root" && pwd -P)" \
        || die "Failed to resolve canonical install lock directory: ${lock_root}"
    LOCK_FILE="${lock_root_real}/.fractalpus-install.lock"
    if [ -L "$LOCK_FILE" ] || [ -d "$LOCK_FILE" ]; then
        die "Refusing to use non-regular lock path: ${LOCK_FILE}"
    fi
    exec 9<>"$LOCK_FILE" || die "Failed to open exclusive lock file at ${LOCK_FILE}."
    if flock_fd_nonblocking 9 "$LOCK_FILE"; then
        LOCK_HELD=1
        return 0
    fi
    { exec 9>&-; } 2>/dev/null || true
    die "Another Fractalpus installation/upgrade holds the exclusive lock at ${LOCK_FILE}."
}

acquire_plugin_lock() {
    local plugin_dir="$1"
    local plugin_parent plugin_leaf plugin_parent_real
    plugin_dir="$(canonicalize_parent_preserve_leaf "$plugin_dir")"
    if [ -z "$plugin_dir" ] || [ "$plugin_dir" = "/" ]; then
        die "Refusing invalid plugin directory for lock derivation: '${plugin_dir}'"
    fi
    plugin_parent="$(dirname "$plugin_dir")"
    plugin_leaf="$(basename "$plugin_dir")"
    mkdir -p "$plugin_parent"
    plugin_parent_real="$(cd -P "$plugin_parent" && pwd -P)" \
        || die "Failed to resolve canonical parent directory for plugin lock: ${plugin_parent}"
    PLUGIN_LOCK_FILE="${plugin_parent_real}/.fractalpus-plugin-${plugin_leaf}.lock"
    if [ -L "$PLUGIN_LOCK_FILE" ] || [ -d "$PLUGIN_LOCK_FILE" ]; then
        die "Refusing to use non-regular plugin lock path: ${PLUGIN_LOCK_FILE}"
    fi
    exec 8<>"$PLUGIN_LOCK_FILE" || die "Failed to open exclusive plugin lock file at ${PLUGIN_LOCK_FILE}."
    if flock_fd_nonblocking 8 "$PLUGIN_LOCK_FILE"; then
        PLUGIN_LOCK_HELD=1
        return 0
    fi
    { exec 8>&-; } 2>/dev/null || true
    die "Another Fractalpus installation holds the exclusive plugin lock at ${PLUGIN_LOCK_FILE}."
}

release_install_lock() {
    if [ "${PLUGIN_LOCK_HELD:-0}" -eq 1 ]; then
        { exec 8>&-; } 2>/dev/null || true
        PLUGIN_LOCK_HELD=0
    fi
    if [ "${LOCK_HELD:-0}" -eq 1 ]; then
        { exec 9>&-; } 2>/dev/null || true
        LOCK_HELD=0
    fi
}

cleanup() {
    local exit_code=$?
    if [ "${ROLLBACK_ARMED:-0}" -eq 1 ]; then
        if ! restore_from_prev; then
            printf 'RollbackFailed: one or more rollback restoration steps failed.\n' >&2
            if [ "$exit_code" -eq 0 ]; then
                exit_code=1
            fi
        fi
    fi
    release_install_lock
    if [ -n "${STAGING_DIR:-}" ] && [ -d "$STAGING_DIR" ]; then
        rm -rf "$STAGING_DIR"
    fi
    if [ -n "${STAGING_PARENT:-}" ] && [ -d "$STAGING_PARENT" ]; then
        rmdir "$STAGING_PARENT" 2>/dev/null || true
    fi
    exit "$exit_code"
}

rc_has_path_entry() {
    local rc_file="$1"
    local target="${2%/}"
    [ -n "$target" ] || target="/"
    awk -v dir="$target" '
        BEGIN {
            found = 0
            in_sq = 0
            in_dq = 0
            esc = 0
            in_word = 0
            tok_val = ""
            tok_was_quoted = 0
            eq_pos = 0
            at_cmd_start = 1
            in_export = 0
        }
        function check_path_val(val,    cnt, entries, k, e) {
            cnt = split(val, entries, ":")
            for (k = 1; k <= cnt; k++) {
                e = entries[k]
                while (length(e) > 1 && substr(e, length(e), 1) == "/") {
                    e = substr(e, 1, length(e) - 1)
                }
                if (e == dir) return 1
            }
            return 0
        }
        function finish_word(    lhs, rhs) {
            if (!in_word) return
            in_word = 0
            if (at_cmd_start && !tok_was_quoted && tok_val == "export") {
                in_export = 1
                at_cmd_start = 0
            } else if ((at_cmd_start || in_export) && !tok_was_quoted && eq_pos > 1) {
                lhs = substr(tok_val, 1, eq_pos - 1)
                rhs = substr(tok_val, eq_pos + 1)
                if (lhs ~ /^[A-Za-z_][A-Za-z0-9_]*\+?$/ ) {
                    if ((lhs == "PATH" || lhs == "PATH+") && check_path_val(rhs)) {
                        found = 1
                        exit 0
                    }
                } else {
                    at_cmd_start = 0
                    in_export = 0
                }
            } else if (in_export && !tok_was_quoted && tok_val ~ /^[A-Za-z_][A-Za-z0-9_]*$/) {
                # Bare exported identifier keeps export assignment context.
            } else {
                at_cmd_start = 0
                in_export = 0
            }
            tok_val = ""
            tok_was_quoted = 0
            eq_pos = 0
        }
        {
            raw = $0
            sub(/\r$/, "", raw)
            n = length(raw)
            i = 1
            while (i <= n) {
                ch = substr(raw, i, 1)
                if (esc) {
                    if (!in_word) { in_word = 1; tok_val = ""; tok_was_quoted = 0; eq_pos = 0 }
                    tok_val = tok_val ch
                    esc = 0
                    i++
                    continue
                }
                if (ch == "\\" && !in_sq) {
                    if (i == n) {
                        # Trailing backslash continues logical line across newline.
                        esc = 1
                        i++
                        continue
                    }
                    if (!in_word) { in_word = 1; tok_val = ""; tok_was_quoted = 0; eq_pos = 0 }
                    if (in_dq) {
                        next_ch = substr(raw, i + 1, 1)
                        if (next_ch == "\"" || next_ch == "\\" || next_ch == "$" || next_ch == "`") {
                            esc = 1
                            if (eq_pos == 0) tok_was_quoted = 1
                            i++
                            continue
                        }
                        tok_val = tok_val ch
                        i++
                        continue
                    }
                    esc = 1
                    if (eq_pos == 0) tok_was_quoted = 1
                    i++
                    continue
                }
                if (ch == "'"'"'" && !in_dq) {
                    if (!in_word) { in_word = 1; tok_val = ""; tok_was_quoted = 0; eq_pos = 0 }
                    in_sq = !in_sq
                    if (eq_pos == 0) tok_was_quoted = 1
                    i++
                    continue
                }
                if (ch == "\"" && !in_sq) {
                    if (!in_word) { in_word = 1; tok_val = ""; tok_was_quoted = 0; eq_pos = 0 }
                    in_dq = !in_dq
                    if (eq_pos == 0) tok_was_quoted = 1
                    i++
                    continue
                }
                if (!in_sq && !in_dq) {
                    if (ch == "#" && !in_word) {
                        break
                    }
                    if (ch ~ /[ \t]/) {
                        finish_word()
                        i++
                        continue
                    }
                    if (ch == ";" || ch == "&" || ch == "|") {
                        finish_word()
                        i++
                        if (i <= n && substr(raw, i, 1) == ch) i++
                        at_cmd_start = 1
                        in_export = 0
                        continue
                    }
                    if (!in_word) { in_word = 1; tok_val = ""; tok_was_quoted = 0; eq_pos = 0 }
                    if (ch == "=" && eq_pos == 0) {
                        eq_pos = length(tok_val) + 1
                    }
                    tok_val = tok_val ch
                    i++
                    continue
                }
                if (!in_word) { in_word = 1; tok_val = ""; tok_was_quoted = 0; eq_pos = 0 }
                tok_val = tok_val ch
                i++
            }
            if (esc && !in_sq) {
                esc = 0
            } else if (in_sq || in_dq) {
                tok_val = tok_val "\n"
            } else {
                finish_word()
                at_cmd_start = 1
                in_export = 0
            }
        }
        END {
            finish_word()
            exit(found ? 0 : 1)
        }
    ' "$rc_file"
}

update_shell_path() {
    local targets=()
    local rc

    if [ -z "${HOME:-}" ]; then
        log "Skipping PATH update: HOME is not set."
        return 0
    fi

    for rc in "${HOME}/.zshrc" "${HOME}/.bashrc" "${HOME}/.profile"; do
        if [ -f "$rc" ]; then
            targets+=("$rc")
        fi
    done

    if [ "${#targets[@]}" -eq 0 ]; then
        targets=("${HOME}/.profile")
    fi

    for rc in "${targets[@]}"; do
        if [ -f "$rc" ] && rc_has_path_entry "$rc" "$INSTALL_DIR"; then
            log "PATH already references ${INSTALL_DIR} in ${rc}; skipping."
            continue
        fi
        printf '\nexport PATH="%s:$PATH"\n' "$INSTALL_DIR" >> "$rc"
        log "Added ${INSTALL_DIR} to PATH in ${rc}."
    done
}

try_fetch_asset() {
    local asset_name="$1"
    local dest="$2"
    case "$BASE_SCHEME" in
        file)
            local src="${BASE_FILE_DIR}/${asset_name}"
            [ -f "$src" ] || return 1
            cp "$src" "$dest"
            ;;
        https)
            local http_code
            http_code="$(curl -sSL --proto '=https' --tlsv1.2 -w '%{http_code}' "${BASE_URL}/${asset_name}" -o "$dest")" \
                || die "Failed to query ${BASE_URL}/${asset_name}"
            if [ "$http_code" = "404" ]; then
                rm -f "$dest"
                return 1
            fi
            [ "$http_code" -ge 200 ] && [ "$http_code" -lt 300 ] \
                || die "Unexpected HTTP ${http_code} downloading ${BASE_URL}/${asset_name}"
            ;;
        http-loopback)
            local http_code
            http_code="$(curl -sS --proto '=http' -w '%{http_code}' "${BASE_URL}/${asset_name}" -o "$dest")" \
                || die "Failed to query ${BASE_URL}/${asset_name}"
            if [ "$http_code" = "404" ]; then
                rm -f "$dest"
                return 1
            fi
            [ "$http_code" -ge 200 ] && [ "$http_code" -lt 300 ] \
                || die "Unexpected HTTP ${http_code} downloading ${BASE_URL}/${asset_name}"
            ;;
        *)
            die "Internal error: unknown base scheme '${BASE_SCHEME}'."
            ;;
    esac
    return 0
}

fetch_sha256_manifest() {
    local dest="$1"
    local required_asset="${2:-}"
    local tmp_cand="${dest}.cand"
    local primary_file="${dest}.primary"
    SUMS_MANIFEST_NAME=""
    : > "$dest"
    rm -f "$primary_file"
    local found_any=0
    for cand_sums in "fractalpus-native-SHA256SUMS.txt" "SHA256SUMS.txt"; do
        if try_fetch_asset "$cand_sums" "$tmp_cand"; then
            # Validate manifest syntax immediately so corrupt manifests fail closed.
            lookup_checksum_strict "$tmp_cand" "__validate_only__" >/dev/null 2>&1 || true
            if [ "$found_any" -eq 0 ]; then
                cp "$tmp_cand" "$dest"
                cp "$tmp_cand" "$primary_file"
                SUMS_MANIFEST_NAME="$cand_sums"
                found_any=1
            else
                # Merge entries: reject conflicts, skip identical duplicates.
                while IFS= read -r mline || [ -n "$mline" ]; do
                    mline="$(printf '%s' "$mline" | tr -d '\r')"
                    case "$mline" in ""|\#*) continue ;; esac
                    mhash="$(printf '%s' "$mline" | sed -E 's/^([0-9a-fA-F]{64}).*$/\1/' | tr '[:upper:]' '[:lower:]')"
                    mname="$(printf '%s' "$mline" | sed -E 's/^[0-9a-fA-F]{64}[[:space:]][[:space:]\*]?//')"
                    mname="${mname#./}"
                    if lookup_checksum_strict "$primary_file" "$mname"; then
                        if [ "$LOOKUP_HASH" != "$mhash" ]; then
                            rm -f "$tmp_cand" "$primary_file"
                            die "Conflicting SHA-256 entry for '${mname}' between ${SUMS_MANIFEST_NAME} and ${cand_sums}."
                        fi
                    else
                        printf '%s  %s\n' "$mhash" "$mname" >> "$dest"
                    fi
                done < "$tmp_cand"
                if [ -n "$required_asset" ] && ! lookup_checksum_strict "$primary_file" "$required_asset" 2>/dev/null; then
                    SUMS_MANIFEST_NAME="$cand_sums"
                fi
            fi
            rm -f "$tmp_cand"
        fi
    done
    rm -f "$primary_file"
    [ "$found_any" -eq 1 ] || die "Neither fractalpus-native-SHA256SUMS.txt nor SHA256SUMS.txt found at ${BASE_URL}."
}

semver_lt() {
    local cur="${1#v}" tgt="${2#v}"
    printf '%s\n%s\n' "$cur" "$tgt" | awk -F. '
        NR==1 { c1=$1+0; c2=$2+0; c3=$3+0 }
        NR==2 { t1=$1+0; t2=$2+0; t3=$3+0 }
        END {
            if (c1 != t1) exit(c1 < t1 ? 0 : 1)
            if (c2 != t2) exit(c2 < t2 ? 0 : 1)
            exit(c3 < t3 ? 0 : 1)
        }
    '
}

RECYCLED_MCP_PIDS=""
recycle_stale_mcp_pids() {
    local target_ver="${1#v}"
    local pid cmd first_tok exe_leaf match_line count pver
    RECYCLED_MCP_PIDS=""
    command -v ps >/dev/null 2>&1 || return 0
    while IFS= read -r line; do
        pid="$(printf '%s' "$line" | awk '{print $1}')"
        cmd="$(printf '%s' "$line" | sed -E 's/^[[:space:]]*[0-9]+[[:space:]]+//')"
        [ -n "$pid" ] && [ "$pid" != "$$" ] || continue
        case "$pid" in *[!0-9]*) continue ;; esac
        first_tok="$(printf '%s' "$cmd" | awk '{print $1}' | tr -d '"'\''')"
        exe_leaf="$(basename "$first_tok" | tr '[:upper:]' '[:lower:]')"
        case "$exe_leaf" in
            fractalpus)
                printf '%s\n' "$cmd" | awk '{exit !($2=="mcp" && $3=="serve")}' || continue
                ;;
            python|python3|python3.*)
                printf '%s\n' "$cmd" | awk '{
                    for (i=2; i<=NF; i++) {
                        if ($i == "-m") exit !($(i+1)=="fractalpus" && $(i+2)=="mcp" && $(i+3)=="serve")
                        if ($i ~ /^-[bBdEhiIOqRsSuvVx]+$/) continue
                        exit 1
                    }
                    exit 1
                }' || continue
                ;;
            *)
                continue
                ;;
        esac
        match_line="$(printf '%s\n' "$cmd" | grep -Eo -- '--version(=|[[:space:]]+)v?[0-9]+\.[0-9]+\.[0-9]+' || true)"
        [ -n "$match_line" ] || continue
        count="$(printf '%s\n' "$match_line" | wc -l | tr -d ' ')"
        [ "$count" = "1" ] || continue
        pver="$(printf '%s\n' "$match_line" | sed -E 's/^--version(=|[[:space:]]+)v?//')"
        if [ -n "$pver" ] && semver_lt "$pver" "$target_ver"; then
            if kill -TERM "$pid" 2>/dev/null; then
                if [ -z "$RECYCLED_MCP_PIDS" ]; then
                    RECYCLED_MCP_PIDS="$pid"
                else
                    RECYCLED_MCP_PIDS="${RECYCLED_MCP_PIDS},${pid}"
                fi
            fi
        fi
    done < <(ps -eo pid=,args=)
}

discover_python_interpreters() {
    seen="|"
    old_ifs="${IFS-}"
    IFS=':'
    for dir in $PATH; do
        [ -n "$dir" ] || dir="."
        for name in python3 python; do
            cand="${dir%/}/${name}"
            [ -f "$cand" ] && [ -x "$cand" ] || continue
            dir_real="$(cd "$(dirname "$cand")" 2>/dev/null && pwd -P)" || continue
            real="${dir_real}/${name}"
            case "$seen" in *"|${real}|"*) continue ;; esac
            seen="${seen}${real}|"
            printf '%s\n' "$real"
        done
    done
    IFS="$old_ifs"
}

sync_local_python_environments() {
    local tag="$1" native_bin="$2" alias_bin="$3"
    local ver="${tag#v}" wheel_url py idx=0 count=0 synced=0
    wheel_url="https://github.com/${REPO_SLUG}/releases/download/${tag}/fractalpus-${ver}-py3-none-any.whl"

    while IFS= read -r py; do
        [ -n "$py" ] || continue
        if [ "$idx" -gt 0 ]; then
            if ! (cd /tmp && PYTHONPATH="" "$py" -B -c "import fractalpus" >/dev/null 2>&1); then
                idx=$((idx + 1))
                continue
            fi
        fi
        idx=$((idx + 1))
        count=$((count + 1))
        if [ "$BASE_SCHEME" != "file" ]; then
            if "$py" -m pip install --upgrade --force-reinstall --no-deps "$wheel_url" >/dev/null 2>&1 \
                || "$py" -m pip install --upgrade --force-reinstall --no-deps "fractalpus==${ver}" >/dev/null 2>&1; then
                synced=$((synced + 1))
            fi
        else
            synced=$((synced + 1))
        fi
    done < <(discover_python_interpreters)

    if [ "$count" -eq 0 ]; then
        log "Python environment sync: 0 Python interpreters detected; skipping cleanly."
        return 0
    fi

    # Always restore native alias symlink if pip overwrote a shim.
    if [ -n "$alias_bin" ] && [ -x "$native_bin" ]; then
        replace_symlink_atomic "fractalpus-native" "$alias_bin" || true
    fi

    if [ "$BASE_SCHEME" = "file" ]; then
        log "Python environment sync: ${count} interpreter(s) detected (local file:// BaseUrl; skipped network pip calls)."
    else
        log "Python environment sync: synced ${synced}/${count} interpreter(s)."
    fi
}

run_downstream_rescue() {
    local tag="$1" native_bin="$2" native_sha="$3" plugin_dir="$4" alias_bin="$5"
    local ver="${tag#v}" wheel_url py first_py="" py_ver py_json="" canary_path="" canary_ok="false" canary_status="skipped_missing"
    local legacy_migrated="false" ss_status="skipped" native_only_json="false"
    wheel_url="https://github.com/${REPO_SLUG}/releases/download/${tag}/fractalpus-${ver}-py3-none-any.whl"

    if [ "$NATIVE_ONLY" -eq 1 ]; then
        native_only_json="true"
        canary_status="skipped_native_only"
        ss_status="skipped_native_only"
    else
        while IFS= read -r py; do
            [ -n "$py" ] || continue
            if [ -z "$first_py" ]; then first_py="$py"; fi
            if [ "$BASE_SCHEME" != "file" ]; then
                "$py" -m pip install --upgrade --force-reinstall --no-deps "$wheel_url" >/dev/null 2>&1 \
                    || "$py" -m pip install --upgrade --force-reinstall "fractalpus==${ver}" >/dev/null 2>&1 || true
            fi
            py_ver="$(cd /tmp && PYTHONPATH="" "$py" -B -c "import fractalpus; print(getattr(fractalpus, '__version__', ''))" 2>/dev/null || true)"
            [ -n "$py_json" ] && py_json="${py_json},"
            py_json="${py_json}{\"interpreter\":\"${py}\",\"version\":\"${py_ver}\"}"
        done < <(discover_python_interpreters)

        # Restore native alias symlink if pip overwrote it.
        if [ -n "$alias_bin" ] && [ -x "$native_bin" ]; then
            replace_symlink_atomic "fractalpus-native" "$alias_bin" || true
        fi

        for cand in \
            "${plugin_dir}/fractalpus/hook_isolation_canary.py" \
            "${plugin_dir}/hook_isolation_canary.py" \
            "$(pwd)/fractalpus/hook_isolation_canary.py"; do
            if [ -f "$cand" ]; then
                canary_path="$cand"
                break
            fi
        done
        # Always invoke hook_isolation_canary.py by resolved path with explicit --plugin-root (NEVER -m with -S).
        if [ -n "$first_py" ] && [ -n "$canary_path" ]; then
            if "$first_py" -I -S -B "$canary_path" --plugin-root "$plugin_dir" --strict >/dev/null 2>&1; then
                canary_ok="true"
                canary_status="passed"
            else
                canary_status="failed"
            fi
        fi
        if [ -n "$first_py" ]; then
            if [ -f ".ops/ORG_CONFIG.json" ]; then
                if "$first_py" -m fractalpus.cli upgrade --migrate-legacy >/dev/null 2>&1; then
                    legacy_migrated="true"
                fi
            fi
            if "$first_py" -B -c "import pathlib, sys; from fractalpus.smartscripts.fleet_starter_pack import run_smartscript_canary; r=run_smartscript_canary(pathlib.Path('.'), heal=True); sys.exit(0 if not r.get('still_degraded') else 1)" >/dev/null 2>&1; then
                ss_status="healthy"
            else
                ss_status="needs_review"
            fi
        fi
    fi
    log "PARITY_RECEIPT={\"schema_version\":\"1.0\",\"rescue_mode\":true,\"native_only\":${native_only_json},\"target_tag\":\"${tag}\",\"pythons\":[${py_json}],\"native_binary\":\"${native_bin}\",\"native_sha256\":\"${native_sha}\",\"mcp_recycled_pids\":\"${RECYCLED_MCP_PIDS}\",\"smartscripts\":\"${ss_status}\",\"hook_canary_ok\":${canary_ok},\"hook_canary_status\":\"${canary_status}\",\"legacy_migrated\":${legacy_migrated}}"
}

main() {
    parse_args "$@"
    detect_platform

    RAW_INSTALL_DIR="$INSTALL_DIR"
    RAW_PLUGIN_DIR="$PLUGIN_DIR"
    INSTALL_DIR="$(canonicalize_parent_preserve_leaf "$INSTALL_DIR")"
    PLUGIN_DIR="$(canonicalize_parent_preserve_leaf "$PLUGIN_DIR")"
    if [ -z "$INSTALL_DIR" ] || [ "$INSTALL_DIR" = "/" ]; then
        die "Refusing root or empty --install-dir."
    fi
    if [ -z "$PLUGIN_DIR" ] || [ "$PLUGIN_DIR" = "/" ]; then
        die "Refusing root or empty --plugin-dir."
    fi

    local install_root
    install_root="$(dirname "$INSTALL_DIR")"
    PREV_DIR="${INSTALL_DIR}/.prev_known_good"
    STAGING_PARENT="${install_root}/.staging"
    validate_non_overlapping_destinations

    if [ -n "$BASE_URL" ]; then
        normalize_base_url "$BASE_URL"
        RESOLVED_TAG="$TAG"
        validate_tag_safe "$RESOLVED_TAG"
    else
        if [ "$TAG" = "latest" ]; then
            if [ "$DRY_RUN" -eq 1 ]; then
                RESOLVED_TAG="latest"
                BASE_SCHEME="https"
                BASE_URL="https://github.com/${REPO_SLUG}/releases/latest/download"
            else
                resolve_latest_tag
                validate_tag_safe "$RESOLVED_TAG"
                BASE_SCHEME="https"
                BASE_URL="https://github.com/${REPO_SLUG}/releases/download/${RESOLVED_TAG}"
            fi
        else
            RESOLVED_TAG="$TAG"
            validate_tag_safe "$RESOLVED_TAG"
            BASE_SCHEME="https"
            BASE_URL="https://github.com/${REPO_SLUG}/releases/download/${RESOLVED_TAG}"
        fi
    fi

    local ver="${RESOLVED_TAG#v}"
    local default_asset="fractalpus-native-${OS}-${ARCH}"
    local native_bin="${INSTALL_DIR}/fractalpus-native"
    local alias_bin="${INSTALL_DIR}/fractalpus"

    if [ "$DRY_RUN" -eq 1 ]; then
        log "Fractalpus install plan (--dry-run):"
        log "  OS/Arch:          ${OS}/${ARCH}"
        log "  Tag:              ${RESOLVED_TAG}"
        log "  Base URL:         ${BASE_URL}"
        log "  Primary asset:    ${default_asset}"
        log "  Install dir:      ${INSTALL_DIR}"
        log "  Native binary:    ${native_bin}"
        log "  Alias symlink:    ${alias_bin} -> fractalpus-native"
        log "  Plugin dir:       ${PLUGIN_DIR}"
        log "  Rollback dir:     ${PREV_DIR}"
        log "  Targets:          ${TARGETS}"
        log "  Sums manifest:    SHA256SUMS.txt (prefers fractalpus-native-SHA256SUMS.txt)"
        log "  Native-only mode: $([ "$NATIVE_ONLY" -eq 1 ] && printf 'enabled' || printf 'disabled')"
        log "  Rescue mode:      $([ "$RESCUE_MODE" -eq 1 ] && printf 'enabled' || printf 'disabled')"
        if [ "$SKIP_PATH_UPDATE" -eq 1 ]; then
            log "  PATH update:      skipped (--skip-path-update)"
        else
            log "  PATH update:      enabled"
        fi
        exit 0
    fi

    detect_sha256_tool

    STAGING_PARENT="${install_root}/.staging"
    mkdir -p "$STAGING_PARENT"
    STAGING_DIR="$(mktemp -d "${STAGING_PARENT}/stage.XXXXXX")" \
        || die "Failed to create unique staging directory under ${STAGING_PARENT}."
    trap cleanup EXIT

    # Download checksum manifest (prefer fractalpus-native-SHA256SUMS.txt, fall back to SHA256SUMS.txt)
    local sums_file="${STAGING_DIR}/SHA256SUMS.txt"
    fetch_sha256_manifest "$sums_file" "fractalpus-native-${OS}-${ARCH}"
    log "Using checksum manifest: ${SUMS_MANIFEST_NAME}."

    # Strictly locate canonical unversioned binary asset (or 3-OS short alias) in SHA256SUMS.txt
    local bin_asset="fractalpus-native-${OS}-${ARCH}"
    local bin_short_alias=""
    if [ "$OS" = "linux" ] && [ "$ARCH" = "x86_64" ]; then
        bin_short_alias="fractalpus-native-linux-x64"
    elif [ "$OS" = "macos" ] && [ "$ARCH" = "arm64" ]; then
        bin_short_alias="fractalpus-native-macos-arm64"
    fi
    local bin_hash=""
    if lookup_checksum_strict "$sums_file" "$bin_asset"; then
        bin_hash="$LOOKUP_HASH"
    elif [ -n "$bin_short_alias" ] && [ "$bin_short_alias" != "$bin_asset" ] && lookup_checksum_strict "$sums_file" "$bin_short_alias"; then
        bin_asset="$bin_short_alias"
        bin_hash="$LOOKUP_HASH"
    else
        die "Canonical binary asset '${bin_asset}' is absent from SHA256SUMS.txt (tag: ${RESOLVED_TAG}). Published release assets: fractalpus-native-windows-x86_64.exe (or fractalpus-native-win-x64.exe), fractalpus-native-linux-x86_64 (or fractalpus-native-linux-x64), fractalpus-native-macos-arm64."
    fi

    # Download & verify primary binary
    local staged_bin="${STAGING_DIR}/${bin_asset}"
    fetch_asset "$bin_asset" "$staged_bin"
    verify_sha256_file "$bin_asset" "$bin_hash"
    log "Verified SHA-256 checksum for ${bin_asset}."

    # Optionally locate, download & verify plugin bundle tarball (skipped in --native-only mode)
    local plugin_asset="" plugin_hash="" staged_plugin=""
    if [ "$NATIVE_ONLY" -eq 0 ]; then
        for cand in \
            "fractalpus-plugin-${ver}.tar.gz" \
            "fractalpus-plugin-${RESOLVED_TAG}.tar.gz" \
            "fractalpus-plugin.tar.gz" \
            "plugin-bundle.tar.gz"; do
            if lookup_checksum_strict "$sums_file" "$cand"; then
                plugin_asset="$cand"
                plugin_hash="$LOOKUP_HASH"
                break
            fi
        done
    fi

    if [ -n "$plugin_asset" ]; then
        staged_plugin="${STAGING_DIR}/${plugin_asset}"
        fetch_asset "$plugin_asset" "$staged_plugin"
        verify_sha256_file "$plugin_asset" "$plugin_hash"
        log "Verified SHA-256 checksum for ${plugin_asset}."
    fi

    # Run pre-activation canary before acquiring activation lock or mutating live dirs
    run_canary "$staged_bin"
    log "Pre-activation canary passed."

    # Validate and extract plugin bundle BEFORE acquiring locks, snapshotting, or arming rollback
    if [ -n "$staged_plugin" ]; then
        prepare_plugin_bundle "$staged_plugin"
    fi

    local stamp_existing_hooks=0 need_plugin_lock=0
    if [ "$NATIVE_ONLY" -eq 0 ] && [ -z "$PLUGIN_SRC_ROOT" ] && [ -f "${PLUGIN_DIR}/hooks.json" ]; then
        stamp_existing_hooks=1
    fi
    if [ -n "$staged_plugin" ] || [ "$stamp_existing_hooks" -eq 1 ]; then
        need_plugin_lock=1
    fi

    # Validate destination path types and non-overlap before acquiring lock or mutating anything
    validate_non_overlapping_destinations
    if { [ -e "$INSTALL_DIR" ] || [ -L "$INSTALL_DIR" ]; } && [ ! -d "$INSTALL_DIR" ]; then
        die "Refusing to install: destination bin path exists and is not a directory: ${INSTALL_DIR}"
    fi
    validate_prev_dir_safe
    if [ "$need_plugin_lock" -eq 1 ]; then
        validate_plugin_subtree_safe
    fi

    # Acquire shared exclusive installation lock (same path & flock(2) protocol as native upgrade.blood)
    acquire_install_lock "$INSTALL_DIR"
    if [ "$need_plugin_lock" -eq 1 ]; then
        acquire_plugin_lock "$PLUGIN_DIR"
    fi

    # Snapshot previous known-good state (isolated per destination bin dir; plugin included when syncing or stamping)
    if [ "$need_plugin_lock" -eq 1 ]; then
        snapshot_prev_known_good 1
    else
        snapshot_prev_known_good 0
    fi

    # Recycle ONLY proven-older fractalpus mcp serve PIDs before swap when --rescue is enabled
    if [ "$RESCUE_MODE" -eq 1 ]; then
        recycle_stale_mcp_pids "$ver"
    fi

    # Atomic swap + symlink + plugin sync + post-swap verification (rollback armed)
    PLUGIN_MUTATED=0
    ROLLBACK_ARMED=1
    mkdir -p "$INSTALL_DIR"
    if [ -d "$native_bin" ]; then
        die "Refusing installation: binary path '${native_bin}' resolves to a directory."
    fi
    if [ -d "$alias_bin" ]; then
        die "Refusing installation: alias path '${alias_bin}' resolves to a directory."
    fi
    mv -f "$staged_bin" "$native_bin" \
        || die "Failed to move staged binary into ${native_bin}."
    replace_symlink_atomic "fractalpus-native" "$alias_bin" \
        || die "Failed to create symlink ${alias_bin} -> fractalpus-native."

    if [ -n "$PLUGIN_SRC_ROOT" ]; then
        sync_plugin_assets "$PLUGIN_SRC_ROOT"
        log "Synced plugin assets into ${PLUGIN_DIR}."
    elif [ "$stamp_existing_hooks" -eq 1 ]; then
        PLUGIN_MUTATED=1
        stamp_installed_hooks_json_python --bare-only "${PLUGIN_DIR}/hooks.json" \
            || die "Failed to stamp absolute Python path into ${PLUGIN_DIR}/hooks.json"
        log "Stamped bare Python commands in ${PLUGIN_DIR}/hooks.json."
    fi

    # Post-swap 5/5 Anti-Brick canary verification:
    local canary_passed=0 canary_total=5 canary_check5_skipped=0
    # 1. Binary file integrity & SHA-256 verified
    local live_sha
    live_sha="$(compute_sha256_value "$native_bin" 2>/dev/null || true)"
    if [ "$live_sha" != "$bin_hash" ]; then
        die "Post-swap verification failed: SHA-256 mismatch on activated binary '${native_bin}'."
    fi
    canary_passed=$((canary_passed + 1))
    # 2. fractalpus-native --version exits 0
    local post_self_test_file="${STAGING_DIR}/post_self_test.out"
    "$native_bin" --version >/dev/null \
        || die "Post-swap verification failed: '${native_bin} --version' exited non-zero."
    canary_passed=$((canary_passed + 1))
    # 3. fractalpus-native self-test --json returns strict UTF-8 top-level boolean ok=true
    "$native_bin" self-test --json > "$post_self_test_file" \
        || die "Post-swap verification failed: '${native_bin} self-test --json' exited non-zero."
    if ! is_self_test_ok_json_file "$post_self_test_file"; then
        die "Post-swap verification failed: '${native_bin} self-test --json' did not report top-level boolean ok=true."
    fi
    canary_passed=$((canary_passed + 1))
    # 4. Alias fractalpus --version exits 0
    "$alias_bin" --version >/dev/null \
        || die "Post-swap verification failed: '${alias_bin} --version' exited non-zero."
    canary_passed=$((canary_passed + 1))
    # 5. Hook isolation / S0 canary probe (or --help in --native-only mode)
    if [ "$NATIVE_ONLY" -eq 1 ]; then
        "$native_bin" --help >/dev/null \
            || die "Post-swap verification failed: '${native_bin} --help' exited non-zero."
        canary_passed=$((canary_passed + 1))
    else
        local canary_py="" canary_path=""
        canary_py="$(discover_python_interpreters | head -n 1 || true)"
        for cand in "${PLUGIN_DIR}/fractalpus/hook_isolation_canary.py" "${PLUGIN_DIR}/hook_isolation_canary.py"; do
            if [ -f "$cand" ]; then
                canary_path="$cand"
                break
            fi
        done
        if [ -n "$canary_py" ] && [ -n "$canary_path" ]; then
            "$canary_py" -I -S -B "$canary_path" --plugin-root "$PLUGIN_DIR" --strict >/dev/null 2>&1 \
                || die "Post-swap verification failed: hook_isolation_canary.py --strict exited non-zero."
            canary_passed=$((canary_passed + 1))
        else
            canary_check5_skipped=1
        fi
    fi

    ROLLBACK_ARMED=0
    if [ "$canary_check5_skipped" -eq 1 ]; then
        log "Anti-Brick canary: ${canary_passed}/${canary_total} passed (check 5 skipped: hook_isolation_canary.py or python unavailable)"
    else
        log "Anti-Brick canary: ${canary_passed}/${canary_total} passed"
    fi
    log "Installed Fractalpus (${RESOLVED_TAG}) to ${native_bin} (symlink: ${alias_bin} -> fractalpus-native)."

    if [ "$SKIP_PATH_UPDATE" -eq 0 ]; then
        update_shell_path
    fi

    if [ "$RESCUE_MODE" -eq 1 ]; then
        run_downstream_rescue "$RESOLVED_TAG" "$native_bin" "$bin_hash" "$PLUGIN_DIR" "$alias_bin"
    elif [ "$NATIVE_ONLY" -eq 0 ]; then
        sync_local_python_environments "$RESOLVED_TAG" "$native_bin" "$alias_bin"
    fi
}

main "$@"
