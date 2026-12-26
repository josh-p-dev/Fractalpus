#!/usr/bin/env bash
set -euo pipefail

REPO_SLUG="josh-p-dev/Fractalpus"
TAG="latest"
INSTALL_DIR="${HOME:+${HOME}/.local/bin}"
PLUGIN_DIR="${HOME:+${HOME}/.gemini/config/plugins/fractalpus}"
BASE_URL=""
DRY_RUN=0
SKIP_PATH_UPDATE=0

STAGING_DIR=""
STAGING_PARENT=""
PREV_DIR=""
LOCK_DIR=""
LOCK_HELD=0
ROLLBACK_ARMED=0
HAD_PREV_BIN=0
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
            die "Unsupported platform: ${raw_os}/${raw_arch}. Published release assets: fractalpus-native-windows-x86_64.exe, fractalpus-native-linux-x86_64, fractalpus-native-macos-arm64."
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

parse_json_canary() {
    # Strict single-document JSON parser in POSIX awk (zero Python).
    # Mode "self-test": outputs "OK" iff input is a single JSON object with top-level boolean "ok": true.
    # Mode "decision": outputs lowercase decision ("allow"|"deny"|"block") iff input is a single JSON
    #   object with consistent string decision in top-level "decision", "permissionDecision", or
    #   depth-2 "hookSpecificOutput"."permissionDecision"; rejects noise, malformed JSON, and conflicts.
    local mode="$1"
    local input="$2"
    printf '%s' "$input" | awk -v mode="$mode" '
        BEGIN { RS = "\0"; ORS = "" }
        {
            s = $0
            n = length(s)
            i = 1
            while (i <= n && substr(s, i, 1) ~ /[ \t\r\n]/) i++
            if (i > n || substr(s, i, 1) != "{") { print "INVALID"; exit 0 }

            depth = 0
            in_str = 0
            esc = 0
            tok = ""
            # Track stack of container types ("{" or "[") and pending key at each depth
            expect_key[1] = 1
            seen_colon[1] = 0
            cur_key[1] = ""
            ok_found = 0
            ok_val = ""
            dec_count = 0
            dec_val = ""
            dec_conflict = 0
            done = 0

            while (i <= n) {
                ch = substr(s, i, 1)
                if (done) {
                    if (ch !~ /[ \t\r\n]/) { print "INVALID"; exit 0 }
                    i++
                    continue
                }
                if (ch ~ /[ \t\r\n]/) { i++; continue }

                if (ch == "{") {
                    depth++
                    ctype[depth] = "{"
                    expect_key[depth] = 1
                    seen_colon[depth] = 0
                    cur_key[depth] = ""
                    i++
                    continue
                }
                if (ch == "}") {
                    if (depth < 1 || ctype[depth] != "{") { print "INVALID"; exit 0 }
                    depth--
                    if (depth == 0) {
                        done = 1
                    } else if (ctype[depth] == "{") {
                        seen_colon[depth] = 0
                        expect_key[depth] = 0
                    }
                    i++
                    continue
                }
                if (ch == "[") {
                    depth++
                    ctype[depth] = "["
                    i++
                    continue
                }
                if (ch == "]") {
                    if (depth < 1 || ctype[depth] != "[") { print "INVALID"; exit 0 }
                    depth--
                    if (depth > 0 && ctype[depth] == "{") {
                        seen_colon[depth] = 0
                        expect_key[depth] = 0
                    }
                    i++
                    continue
                }
                if (ch == ":") {
                    if (depth < 1 || ctype[depth] != "{" || seen_colon[depth]) { print "INVALID"; exit 0 }
                    seen_colon[depth] = 1
                    expect_key[depth] = 0
                    i++
                    continue
                }
                if (ch == ",") {
                    if (depth < 1) { print "INVALID"; exit 0 }
                    if (ctype[depth] == "{") {
                        expect_key[depth] = 1
                        seen_colon[depth] = 0
                        cur_key[depth] = ""
                    }
                    i++
                    continue
                }
                if (ch == "\"") {
                    i++
                    val = ""
                    closed = 0
                    while (i <= n) {
                        c = substr(s, i, 1)
                        if (c == "\\") {
                            i++
                            if (i > n) { print "INVALID"; exit 0 }
                            val = val substr(s, i, 1)
                            i++
                            continue
                        }
                        if (c == "\"") {
                            closed = 1
                            i++
                            break
                        }
                        val = val c
                        i++
                    }
                    if (!closed) { print "INVALID"; exit 0 }

                    if (depth >= 1 && ctype[depth] == "{") {
                        if (expect_key[depth]) {
                            cur_key[depth] = val
                            expect_key[depth] = 0
                        } else if (seen_colon[depth]) {
                            k = cur_key[depth]
                            if (mode == "self-test" && depth == 1 && k == "ok") {
                                # String "true" is NOT boolean true
                                ok_found = 1
                                ok_val = "NONBOOL"
                            } else if (mode == "decision") {
                                is_target = (depth == 1 && (k == "decision" || k == "permissionDecision")) || (depth == 2 && cur_key[1] == "hookSpecificOutput" && k == "permissionDecision")
                                if (is_target) {
                                    lv = tolower(val)
                                    gsub(/^[ \t\r\n]+|[ \t\r\n]+$/, "", lv)
                                    if (dec_count == 0) {
                                        dec_val = lv
                                    } else if (dec_val != lv) {
                                        dec_conflict = 1
                                    }
                                    dec_count++
                                }
                            }
                            seen_colon[depth] = 0
                        } else {
                            print "INVALID"; exit 0
                        }
                    }
                    continue
                }
                # Unquoted primitive (true, false, null, number)
                start = i
                while (i <= n && substr(s, i, 1) !~ /[ \t\r\n,\}\]:]/) i++
                prim = substr(s, start, i - start)
                if (prim !~ /^(true|false|null|-?[0-9]+(\.[0-9]+)?([eE][+-]?[0-9]+)?)$/) {
                    print "INVALID"; exit 0
                }
                if (depth >= 1 && ctype[depth] == "{") {
                    if (!seen_colon[depth]) { print "INVALID"; exit 0 }
                    k = cur_key[depth]
                    if (mode == "self-test" && depth == 1 && k == "ok") {
                        ok_found = 1
                        ok_val = (prim == "true") ? "TRUE" : "FALSE"
                    } else if (mode == "decision") {
                        is_target = (depth == 1 && (k == "decision" || k == "permissionDecision")) || (depth == 2 && cur_key[1] == "hookSpecificOutput" && k == "permissionDecision")
                        if (is_target) {
                            dec_conflict = 1
                        }
                    }
                    seen_colon[depth] = 0
                }
            }

            if (!done || depth != 0) { print "INVALID"; exit 0 }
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
    local self_test_out benign_out benign_rc secret_out secret_rc

    chmod +x "$bin" || die "Failed to mark staged binary executable: ${bin}"

    # Step 1: self-test --json must exit 0 and emit a single JSON object with top-level boolean ok=true
    self_test_out="$("$bin" self-test --json)" \
        || die "Pre-activation canary failed: 'self-test --json' exited non-zero."
    if ! is_self_test_ok_json "$self_test_out"; then
        die "Pre-activation canary failed: 'self-test --json' did not report top-level boolean ok=true."
    fi

    # Step 2: benign safety hook probe on production route 'hooks safety'
    # Must exit 0 AND return explicit structured allow JSON.
    benign_payload='{"tool_name":"run_command","tool_input":{"CommandLine":"git status"}}'
    set +e
    benign_out="$(printf '%s' "$benign_payload" | "$bin" hooks safety 2>/dev/null)"
    benign_rc=$?
    set -e

    if [ "$benign_rc" -ne 0 ]; then
        die "Pre-activation canary failed: benign 'hooks safety' exited with code ${benign_rc}."
    fi
    if ! is_allow_json "$benign_out"; then
        die "Pre-activation canary failed: benign 'hooks safety' did not return explicit allow JSON."
    fi

    # Step 3: secret-leak probe on production route 'hooks safety'
    # Dynamically assemble canary token so no literal token exists in install.sh.
    # Must exit 0 AND return explicit structured deny/block JSON (never treat crashes as denials).
    secret_token="$(printf 'sk-%s-%s' 'ant-canary' '00000000000000000000000000000000')"
    secret_payload="$(printf '{"tool_name":"run_command","tool_input":{"CommandLine":"echo %s"}}' "$secret_token")"

    set +e
    secret_out="$(printf '%s' "$secret_payload" | "$bin" hooks safety 2>/dev/null)"
    secret_rc=$?
    set -e

    if [ "$secret_rc" -ne 0 ]; then
        die "Pre-activation canary failed: secret-leak 'hooks safety' exited with code ${secret_rc} instead of structured deny JSON."
    fi
    if ! is_deny_json "$secret_out"; then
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

sync_plugin_assets() {
    local tarball="$1"
    local extract_dir="${STAGING_DIR}/plugin_extract"
    local src_root=""
    local child_count child
    local item

    validate_tarball_safe "$tarball"
    mkdir -p "$extract_dir"
    tar -xzf "$tarball" -C "$extract_dir" || die "Failed to extract plugin bundle tarball."

    # Support files either at archive root or nested in a single top-level directory
    if [ -f "${extract_dir}/hooks.json" ] || [ -f "${extract_dir}/plugin.json" ] || \
       [ -d "${extract_dir}/pcp" ] || [ -d "${extract_dir}/skills" ] || [ -d "${extract_dir}/rules" ]; then
        src_root="$extract_dir"
    else
        child_count=0
        child=""
        for entry in "$extract_dir"/*; do
            [ -e "$entry" ] || continue
            child_count=$((child_count + 1))
            child="$entry"
        done
        if [ "$child_count" -eq 1 ] && [ -d "$child" ]; then
            src_root="$child"
        else
            src_root="$extract_dir"
        fi
    fi

    mkdir -p "$PLUGIN_DIR"

    for item in hooks.json plugin.json; do
        if [ -f "${src_root}/${item}" ]; then
            cp -f "${src_root}/${item}" "${PLUGIN_DIR}/${item}" \
                || die "Failed to sync plugin file: ${item}"
        fi
    done

    for item in pcp skills; do
        if [ -d "${src_root}/${item}" ]; then
            rm -rf "${PLUGIN_DIR:?}/${item}"
            cp -Rp "${src_root}/${item}" "${PLUGIN_DIR}/${item}" \
                || die "Failed to sync plugin directory: ${item}"
        fi
    done

    if [ -f "${src_root}/rules/AGENTS.md" ]; then
        mkdir -p "${PLUGIN_DIR}/rules"
        cp -f "${src_root}/rules/AGENTS.md" "${PLUGIN_DIR}/rules/AGENTS.md" \
            || die "Failed to sync plugin file: rules/AGENTS.md"
    fi
}

snapshot_prev_known_good() {
    local prev_new="${STAGING_DIR}/prev_new"
    local prev_old="${STAGING_DIR}/prev_old"
    local native_bin="${INSTALL_DIR}/fractalpus-native"
    local alias_bin="${INSTALL_DIR}/fractalpus"

    mkdir -p "$prev_new"
    HAD_PREV_BIN=0
    HAD_PREV_ALIAS_TYPE="none"
    HAD_PREV_ALIAS_TARGET=""
    HAD_PREV_PLUGIN=0

    if [ -f "$native_bin" ]; then
        cp -p "$native_bin" "${prev_new}/fractalpus-native" \
            || die "Failed to snapshot existing binary into .prev_known_good."
        HAD_PREV_BIN=1
    fi

    if [ -L "$alias_bin" ]; then
        HAD_PREV_ALIAS_TARGET="$(readlink "$alias_bin")" \
            || die "Failed to read existing alias symlink target."
        printf '%s' "$HAD_PREV_ALIAS_TARGET" > "${prev_new}/fractalpus.symlink_target" \
            || die "Failed to record existing alias symlink target in .prev_known_good."
        HAD_PREV_ALIAS_TYPE="symlink"
    elif [ -f "$alias_bin" ]; then
        cp -p "$alias_bin" "${prev_new}/fractalpus" \
            || die "Failed to snapshot existing legacy binary alias into .prev_known_good."
        HAD_PREV_ALIAS_TYPE="file"
    fi

    if [ -d "$PLUGIN_DIR" ]; then
        cp -Rp "$PLUGIN_DIR" "${prev_new}/plugin" \
            || die "Failed to snapshot existing plugin directory into .prev_known_good."
        HAD_PREV_PLUGIN=1
    fi

    if [ -e "$PREV_DIR" ]; then
        mv "$PREV_DIR" "$prev_old" \
            || die "Failed to rotate existing .prev_known_good directory."
    fi

    if ! mv "$prev_new" "$PREV_DIR"; then
        if [ -e "$prev_old" ]; then
            mv "$prev_old" "$PREV_DIR" || true
        fi
        die "Failed to commit .prev_known_good snapshot."
    fi
}

restore_from_prev() {
    set +e
    printf 'Rolling back to previous known-good state...\n' >&2
    local native_bin="${INSTALL_DIR}/fractalpus-native"
    local alias_bin="${INSTALL_DIR}/fractalpus"

    if [ "$HAD_PREV_BIN" -eq 1 ] && [ -f "${PREV_DIR}/fractalpus-native" ]; then
        mkdir -p "$INSTALL_DIR"
        cp -p "${PREV_DIR}/fractalpus-native" "${native_bin}.rollback.$$" \
            && mv -f "${native_bin}.rollback.$$" "$native_bin"
    elif [ "$HAD_PREV_BIN" -eq 0 ]; then
        rm -f "$native_bin"
    fi

    case "$HAD_PREV_ALIAS_TYPE" in
        symlink)
            mkdir -p "$INSTALL_DIR"
            if [ -n "$HAD_PREV_ALIAS_TARGET" ]; then
                ln -sf "$HAD_PREV_ALIAS_TARGET" "$alias_bin"
            elif [ -f "${PREV_DIR}/fractalpus.symlink_target" ]; then
                ln -sf "$(cat "${PREV_DIR}/fractalpus.symlink_target")" "$alias_bin"
            fi
            ;;
        file)
            if [ -f "${PREV_DIR}/fractalpus" ]; then
                mkdir -p "$INSTALL_DIR"
                cp -p "${PREV_DIR}/fractalpus" "${alias_bin}.rollback.$$" \
                    && mv -f "${alias_bin}.rollback.$$" "$alias_bin"
            fi
            ;;
        none|*)
            rm -f "$alias_bin"
            ;;
    esac

    if [ "${PLUGIN_MUTATED:-0}" -eq 1 ]; then
        if [ "$HAD_PREV_PLUGIN" -eq 1 ] && [ -d "${PREV_DIR}/plugin" ]; then
            rm -rf "$PLUGIN_DIR"
            mkdir -p "$(dirname "$PLUGIN_DIR")"
            cp -Rp "${PREV_DIR}/plugin" "$PLUGIN_DIR"
        elif [ "$HAD_PREV_PLUGIN" -eq 0 ] && [ -d "$PLUGIN_DIR" ] && [ ! -L "$PLUGIN_DIR" ]; then
            rm -rf "$PLUGIN_DIR"
        fi
    fi
}

acquire_install_lock() {
    local lock_root="$1"
    mkdir -p "$lock_root"
    LOCK_FILE="${lock_root}/.fractalpus-install.lock"
    LOCK_DIR="${lock_root}/.fractalpus-install.lock.d"
    LOCK_MODE=""
    LOCK_TOKEN="$$-$(date +%s 2>/dev/null || echo 0)-${RANDOM:-0}"

    # Shared OS-backed flock lock (same path & flock protocol as native upgrade.blood).
    if command -v flock >/dev/null 2>&1; then
        exec 9>"$LOCK_FILE" || die "Failed to open exclusive lock file at ${LOCK_FILE}."
        if flock -n 9; then
            LOCK_MODE="flock"
            LOCK_HELD=1
            return 0
        fi
        exec 9>&- || true
        die "Another Fractalpus installation/upgrade holds the exclusive lock at ${LOCK_FILE}."
    fi

    # Fallback (macOS without flock): atomic mkdir with serialized rename-based stale reclamation
    # and owner-token verification on release.
    if mkdir "$LOCK_DIR" 2>/dev/null; then
        printf '%s\n' "$$" > "${LOCK_DIR}/pid"
        printf '%s\n' "$LOCK_TOKEN" > "${LOCK_DIR}/token"
        LOCK_MODE="mkdir"
        LOCK_HELD=1
        return 0
    fi

    if [ -f "${LOCK_DIR}/pid" ]; then
        local holder_pid
        holder_pid="$(cat "${LOCK_DIR}/pid" 2>/dev/null || true)"
        if [ -n "$holder_pid" ] && ! kill -0 "$holder_pid" 2>/dev/null; then
            local reclaim_dir="${LOCK_DIR}.reclaim.$$.${RANDOM:-0}"
            if mv "$LOCK_DIR" "$reclaim_dir" 2>/dev/null; then
                rm -rf "$reclaim_dir"
                if mkdir "$LOCK_DIR" 2>/dev/null; then
                    printf '%s\n' "$$" > "${LOCK_DIR}/pid"
                    printf '%s\n' "$LOCK_TOKEN" > "${LOCK_DIR}/token"
                    LOCK_MODE="mkdir"
                    LOCK_HELD=1
                    return 0
                fi
            fi
        fi
    fi
    die "Another Fractalpus installation/upgrade holds the exclusive lock at ${LOCK_DIR}."
}

release_install_lock() {
    if [ "${LOCK_HELD:-0}" -eq 1 ]; then
        if [ "${LOCK_MODE:-}" = "flock" ]; then
            exec 9>&- 2>/dev/null || true
        elif [ "${LOCK_MODE:-}" = "mkdir" ] && [ -n "${LOCK_DIR:-}" ] && [ -d "$LOCK_DIR" ]; then
            local current_token
            current_token="$(cat "${LOCK_DIR}/token" 2>/dev/null || true)"
            if [ "$current_token" = "${LOCK_TOKEN:-}" ]; then
                rm -rf "$LOCK_DIR"
            fi
        fi
        LOCK_HELD=0
    fi
}

cleanup() {
    local exit_code=$?
    if [ "${ROLLBACK_ARMED:-0}" -eq 1 ]; then
        restore_from_prev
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
    local target="$2"
    awk -v dir="$target" '
        /^[[:space:]]*#/ { next }
        {
            line = $0
            start = 1
            dlen = length(dir)
            while ((idx = index(substr(line, start), dir)) > 0) {
                pos = start + idx - 1
                prev = (pos > 1) ? substr(line, pos - 1, 1) : ""
                after = substr(line, pos + dlen, 1)
                prev_ok = (prev == "" || prev == "=" || prev == ":" || prev == "\"" || prev == "'"'"'" || prev == " " || prev == "\t")
                after_ok = (after == "" || after == ":" || after == "\"" || after == "'"'"'" || after == " " || after == "\t")
                if (prev_ok && after_ok) {
                    found = 1
                    exit 0
                }
                start = pos + 1
            }
        }
        END { exit(found ? 0 : 1) }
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

main() {
    parse_args "$@"
    detect_platform

    local install_root
    install_root="$(dirname "$INSTALL_DIR")"
    PREV_DIR="${install_root}/.prev_known_good"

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

    # Download SHA256SUMS.txt
    local sums_file="${STAGING_DIR}/SHA256SUMS.txt"
    fetch_asset "SHA256SUMS.txt" "$sums_file"

    # Strictly locate canonical unversioned binary asset in SHA256SUMS.txt (no legacy versioned fallback)
    local bin_asset="fractalpus-native-${OS}-${ARCH}"
    local bin_hash=""
    if lookup_checksum_strict "$sums_file" "$bin_asset"; then
        bin_hash="$LOOKUP_HASH"
    else
        die "Canonical binary asset '${bin_asset}' is absent from SHA256SUMS.txt (tag: ${RESOLVED_TAG}). Published release assets: fractalpus-native-windows-x86_64.exe, fractalpus-native-linux-x86_64, fractalpus-native-macos-arm64."
    fi

    # Download & verify primary binary
    local staged_bin="${STAGING_DIR}/${bin_asset}"
    fetch_asset "$bin_asset" "$staged_bin"
    verify_sha256_file "$bin_asset" "$bin_hash"
    log "Verified SHA-256 checksum for ${bin_asset}."

    # Optionally locate, download & verify plugin bundle tarball
    local plugin_asset="" plugin_hash="" staged_plugin=""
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

    if [ -n "$plugin_asset" ]; then
        staged_plugin="${STAGING_DIR}/${plugin_asset}"
        fetch_asset "$plugin_asset" "$staged_plugin"
        verify_sha256_file "$plugin_asset" "$plugin_hash"
        log "Verified SHA-256 checksum for ${plugin_asset}."
    fi

    # Run pre-activation canary before acquiring activation lock or mutating live dirs
    run_canary "$staged_bin"
    log "Pre-activation canary passed."

    # Validate destination path types before acquiring lock or mutating anything
    if [ -e "$INSTALL_DIR" ] && [ ! -d "$INSTALL_DIR" ]; then
        die "Refusing to install: destination bin path exists and is not a directory: ${INSTALL_DIR}"
    fi
    if [ -n "$staged_plugin" ] && { [ -e "$PLUGIN_DIR" ] || [ -L "$PLUGIN_DIR" ]; } && [ ! -d "$PLUGIN_DIR" ]; then
        die "Refusing to sync plugin assets: destination exists and is not a directory: ${PLUGIN_DIR}"
    fi

    # Acquire shared exclusive installation lock (same path as native upgrade.blood)
    acquire_install_lock "$INSTALL_DIR"

    # Snapshot previous known-good state
    snapshot_prev_known_good

    # Atomic swap + symlink + plugin sync + post-swap verification (rollback armed)
    PLUGIN_MUTATED=0
    ROLLBACK_ARMED=1
    mkdir -p "$INSTALL_DIR"
    mv -f "$staged_bin" "$native_bin" \
        || die "Failed to move staged binary into ${native_bin}."
    ln -sf "fractalpus-native" "$alias_bin" \
        || die "Failed to create symlink ${alias_bin} -> fractalpus-native."

    if [ -n "$staged_plugin" ]; then
        PLUGIN_MUTATED=1
        sync_plugin_assets "$staged_plugin"
        log "Synced plugin assets into ${PLUGIN_DIR}."
    fi

    # Post-swap verification
    "$native_bin" --version >/dev/null \
        || die "Post-swap verification failed: '${native_bin} --version' exited non-zero."
    "$native_bin" self-test --json >/dev/null \
        || die "Post-swap verification failed: '${native_bin} self-test --json' exited non-zero."
    "$alias_bin" --version >/dev/null \
        || die "Post-swap verification failed: '${alias_bin} --version' exited non-zero."

    ROLLBACK_ARMED=0
    log "Installed Fractalpus (${RESOLVED_TAG}) to ${native_bin} (symlink: ${alias_bin} -> fractalpus-native)."

    if [ "$SKIP_PATH_UPDATE" -eq 0 ]; then
        update_shell_path
    fi
}

main "$@"
