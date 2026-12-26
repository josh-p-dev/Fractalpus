#!/bin/sh
# Zero-Python Blood toolchain bootstrapper, verifier, preflight, cache-prune, and hazard-scan CLI.
# POSIX sh compatible (Linux / macOS / Git Bash). Zero Python or jq dependency.

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
DEFAULT_LOCKFILE="$SCRIPT_DIR/toolchain.lock.json"
DEFAULT_CHECKSUMS="$SCRIPT_DIR/SHA256SUMS.txt"
DEFAULT_VERSION_FILE="$SCRIPT_DIR/BLOOD_VERSION"

json_escape() {
    printf '%s' "$1" | awk '
        BEGIN { ORS="" }
        {
            gsub(/\\/, "\\\\")
            gsub(/"/, "\\\"")
            gsub(/\t/, "\\t")
            gsub(/\r/, "\\r")
            if (NR > 1) printf "\\n"
            printf "%s", $0
        }
    '
}

emit_simple() {
    _cmd="$1"
    _ok="$2"
    _msg="$3"
    _as_json="$4"
    _extra="${5:-}"
    if [ "$_as_json" = "1" ]; then
        if [ "$_ok" = "true" ]; then
            printf '{\n  "command": "%s",\n  "ok": true,\n  "message": "%s"%s\n}\n' \
                "$(json_escape "$_cmd")" "$(json_escape "$_msg")" "$_extra"
        else
            printf '{\n  "command": "%s",\n  "ok": false,\n  "error": "%s"%s\n}\n' \
                "$(json_escape "$_cmd")" "$(json_escape "$_msg")" "$_extra"
        fi
    else
        if [ "$_ok" = "true" ]; then
            printf '[OK] %s: %s\n' "$_cmd" "$_msg"
        else
            printf '[FAIL] %s: %s\n' "$_cmd" "$_msg"
        fi
    fi
}

detect_platform() {
    _sys=$(uname -s | tr '[:upper:]' '[:lower:]')
    _mach=$(uname -m | tr '[:upper:]' '[:lower:]')

    case "$_mach" in
        x86_64|amd64|x64) _arch="x86_64" ;;
        aarch64|arm64) _arch="arm64" ;;
        *)
            printf 'Unsupported CPU architecture: %s\n' "$_mach" >&2
            return 1
            ;;
    esac

    case "$_sys" in
        linux*) _plat="linux-$_arch" ;;
        darwin*) _plat="macos-$_arch" ;;
        mingw*|msys*|cygwin*) _plat="windows-$_arch" ;;
        *)
            printf 'Unsupported operating system: %s\n' "$_sys" >&2
            return 1
            ;;
    esac

    validate_platform "$_plat"
}

validate_platform() {
    case "$1" in
        linux-x86_64|linux-arm64|macos-arm64|windows-x86_64)
            printf '%s' "$1"
            return 0
            ;;
        *)
            printf 'Unsupported or unpinned Blood platform: %s\n' "$1" >&2
            return 1
            ;;
    esac
}

compute_sha256() {
    _file="$1"
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$_file" | awk '{print tolower($1)}'
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$_file" | awk '{print tolower($1)}'
    elif command -v openssl >/dev/null 2>&1; then
        openssl dgst -sha256 "$_file" | awk '{print tolower($NF)}'
    else
        printf 'No SHA-256 tool found (need sha256sum, shasum, or openssl)\n' >&2
        return 1
    fi
}

is_valid_sha256() {
    case "$1" in
        *[!0-9a-f]*) return 1 ;;
    esac
    [ "${#1}" -eq 64 ]
}

# Parse top-level string field from toolchain.lock.json without jq/python
lockfile_get_top() {
    _lf="$1"
    _key="$2"
    awk -v k="$_key" '
        BEGIN { depth = 0 }
        {
            line = $0
            if (depth == 1 && line ~ "\"" k "\"[[:space:]]*:") {
                sub(/^[^:]*:[[:space:]]*"/, "", line)
                sub(/".*$/, "", line)
                print line
                exit 0
            }
            n1 = gsub(/\{/, "{", line)
            n2 = gsub(/\}/, "}", line)
            depth += (n1 - n2)
        }
    ' "$_lf"
}

# Parse per-platform string field from toolchain.lock.json without jq/python
lockfile_get_platform_field() {
    _lf="$1"
    _plat="$2"
    _field="$3"
    awk -v plat="$_plat" -v field="$_field" '
        BEGIN { in_platforms = 0; in_plat = 0; depth = 0 }
        {
            raw = $0
            if (!in_platforms && raw ~ /"platforms"[[:space:]]*:[[:space:]]*\{/) {
                in_platforms = 1
                depth = 1
                next
            }
            if (in_platforms) {
                if (!in_plat && depth == 1 && raw ~ "\"" plat "\"[[:space:]]*:[[:space:]]*\\{") {
                    in_plat = 1
                    depth = 2
                    next
                }
                if (in_plat && depth == 2 && raw ~ "\"" field "\"[[:space:]]*:") {
                    val = raw
                    sub(/^[^:]*:[[:space:]]*"/, "", val)
                    sub(/".*$/, "", val)
                    print val
                    exit 0
                }
                tmp = raw
                n1 = gsub(/\{/, "{", tmp)
                n2 = gsub(/\}/, "}", tmp)
                depth += (n1 - n2)
                if (in_plat && depth < 2) {
                    in_plat = 0
                }
                if (depth <= 0) {
                    in_platforms = 0
                }
            }
        }
    ' "$_lf"
}

checksums_get_sha256() {
    _cs="$1"
    _fname="$2"
    awk -v target="$_fname" '
        /^[[:space:]]*$/ || /^[[:space:]]*#/ { next }
        {
            digest = tolower($1)
            $1 = ""
            sub(/^[[:space:]]+/, "", $0)
            sub(/^\*/, "", $0)
            sub(/[[:space:]]+$/, "", $0)
            if (digest !~ /^[0-9a-f]{64}$/) {
                print "__MALFORMED__"
                exit 1
            }
            if ($0 == target) {
                print digest
                found = 1
                exit 0
            }
        }
        END {
            if (!found) exit 2
        }
    ' "$_cs"
}

read_pinned_version() {
    _lf="${1:-$DEFAULT_LOCKFILE}"
    if [ -f "$DEFAULT_VERSION_FILE" ]; then
        _v=$(tr -d ' \t\r\n' < "$DEFAULT_VERSION_FILE")
        if [ -n "$_v" ]; then
            printf '%s' "$_v"
            return 0
        fi
    fi
    if [ -f "$_lf" ]; then
        _v=$(lockfile_get_top "$_lf" "version")
        if [ -n "$_v" ]; then
            printf '%s' "$_v"
            return 0
        fi
    fi
    printf '0.0.23'
}

resolve_isolated_db() {
    _slot="$1"
    _base="${2:-}"
    if [ -z "$_slot" ] || [ "$_slot" = "." ] || [ "$_slot" = ".." ]; then
        printf 'Unsafe worker_slot: %s\n' "$_slot" >&2
        return 1
    fi
    case "$_slot" in
        */*|*\\*|*..*)
            printf 'Unsafe worker_slot: %s\n' "$_slot" >&2
            return 1
            ;;
        *[!A-Za-z0-9._-]*)
            printf 'Unsafe worker_slot: %s\n' "$_slot" >&2
            return 1
            ;;
    esac
    if [ -z "$_base" ]; then
        _tmp="${TMPDIR:-/tmp}"
        _base="${_tmp%/}/blood-db"
    fi
    printf '%s/%s' "${_base%/}" "$_slot"
}

verify_archive_cmd() {
    _archive="$1"
    _plat_in="$2"
    _lockfile="$3"
    _checksums="$4"
    _as_json="$5"

    if [ -n "$_plat_in" ]; then
        _plat=$(validate_platform "$_plat_in") || {
            emit_simple "verify-archive" "false" "Unsupported or unpinned platform: $_plat_in" "$_as_json"
            return 1
        }
    else
        _plat=$(detect_platform) || {
            emit_simple "verify-archive" "false" "Unsupported host platform" "$_as_json"
            return 1
        }
    fi

    if [ ! -f "$_archive" ]; then
        emit_simple "verify-archive" "false" "Archive file not found: $_archive" "$_as_json"
        return 1
    fi
    if [ ! -f "$_lockfile" ]; then
        emit_simple "verify-archive" "false" "Lockfile not found: $_lockfile" "$_as_json"
        return 1
    fi
    if [ ! -f "$_checksums" ]; then
        emit_simple "verify-archive" "false" "Checksums file not found: $_checksums" "$_as_json"
        return 1
    fi

    _expected_name=$(lockfile_get_platform_field "$_lockfile" "$_plat" "archive")
    _lock_sha=$(lockfile_get_platform_field "$_lockfile" "$_plat" "sha256" | tr '[:upper:]' '[:lower:]')
    if [ -z "$_expected_name" ] || ! is_valid_sha256 "$_lock_sha"; then
        emit_simple "verify-archive" "false" "Lockfile entry for '$_plat' is missing valid archive/sha256" "$_as_json"
        return 1
    fi

    _sums_sha=$(checksums_get_sha256 "$_checksums" "$_expected_name") || {
        emit_simple "verify-archive" "false" "Archive '$_expected_name' not found or malformed in checksums file" "$_as_json"
        return 1
    }

    if [ "$_lock_sha" != "$_sums_sha" ]; then
        emit_simple "verify-archive" "false" "Lockfile SHA-256 ($_lock_sha) disagrees with SHA256SUMS.txt ($_sums_sha) for $_expected_name" "$_as_json"
        return 1
    fi

    _actual_sha=$(compute_sha256 "$_archive") || {
        emit_simple "verify-archive" "false" "Failed to compute SHA-256 for $_archive" "$_as_json"
        return 1
    }

    if [ "$_actual_sha" != "$_lock_sha" ]; then
        _aname=$(basename -- "$_archive")
        emit_simple "verify-archive" "false" "SHA-256 mismatch for $_aname: expected $_lock_sha, got $_actual_sha" "$_as_json"
        return 1
    fi

    _aname=$(basename -- "$_archive")
    _extra=$(printf ',\n  "platform": "%s",\n  "expected_archive_name": "%s",\n  "lockfile_sha256": "%s",\n  "checksums_sha256": "%s",\n  "actual_sha256": "%s"' \
        "$(json_escape "$_plat")" "$(json_escape "$_expected_name")" "$_lock_sha" "$_sums_sha" "$_actual_sha")
    emit_simple "verify-archive" "true" "Verified $_aname ($_actual_sha)" "$_as_json" "$_extra"
    return 0
}

validate_member_path() {
    _m="$1"
    if [ -z "$_m" ]; then
        printf 'Unsafe empty archive member name\n' >&2
        return 1
    fi
    case "$_m" in
        /*|~*|*\\*)
            printf 'Path traversal rejected (absolute/backslash): %s\n' "$_m" >&2
            return 1
            ;;
        [A-Za-z]:*)
            printf 'Path traversal rejected (drive letter): %s\n' "$_m" >&2
            return 1
            ;;
        ..|../*|*/..|*/../*)
            printf 'Path traversal rejected (.. segment): %s\n' "$_m" >&2
            return 1
            ;;
    esac
    return 0
}

extract_tar_safely() {
    _archive="$1"
    _stage="$2"
    case "$_archive" in
        *.tar.gz|*.tgz) _list_v="-tzvf"; _list_n="-tzf"; _ext="-xzf" ;;
        *.tar)          _list_v="-tvf";  _list_n="-tf";  _ext="-xf" ;;
        *) printf 'Unsupported tar format: %s\n' "$_archive" >&2; return 1 ;;
    esac

    # Reject symlinks, hardlinks, devices, FIFOs, sockets
    if ! tar "$_list_v" "$_archive" | awk '
        /^[[:space:]]*$/ { next }
        {
            c = substr($0, 1, 1)
            if (c != "-" && c != "d") {
                print "Rejected symlink/hardlink/special tar entry: " $0 > "/dev/stderr"
                exit 1
            }
        }
    '; then
        return 1
    fi

    # Reject path traversal entries before extraction
    _names=$(tar "$_list_n" "$_archive")
    _old_ifs=$IFS
    IFS='
'
    for _entry in $_names; do
        if ! validate_member_path "$_entry"; then
            IFS=$_old_ifs
            return 1
        fi
    done
    IFS=$_old_ifs

    tar "$_ext" "$_archive" -C "$_stage"
}

extract_zip_safely() {
    _archive="$1"
    _stage="$2"
    if ! command -v unzip >/dev/null 2>&1; then
        printf 'unzip tool not found for extracting %s\n' "$_archive" >&2
        return 1
    fi

    if command -v zipinfo >/dev/null 2>&1; then
        if ! zipinfo -l "$_archive" | awk '
            /^Archive:/ || /^[0-9]+ files,/ || /^[[:space:]]*$/ { next }
            {
                c = substr($1, 1, 1)
                if (c == "l" || c == "c" || c == "b" || c == "p" || c == "s") {
                    print "Rejected special/symlink zip entry: " $0 > "/dev/stderr"
                    exit 1
                }
            }
        '; then
            return 1
        fi
    fi

    _names=$(unzip -Z -1 "$_archive")
    _old_ifs=$IFS
    IFS='
'
    for _entry in $_names; do
        if ! validate_member_path "$_entry"; then
            IFS=$_old_ifs
            return 1
        fi
    done
    IFS=$_old_ifs

    unzip -q "$_archive" -d "$_stage"
}

download_https_archive() {
    _url="$1"
    _dest_file="$2"
    _repo="$3"
    _tag="$4"
    _aname="$5"

    case "$_url" in
        https://*) ;;
        *)
            printf 'Refusing non-HTTPS download URL: %s\n' "$_url" >&2
            return 1
            ;;
    esac

    if command -v curl >/dev/null 2>&1; then
        if curl --proto '=https' --tlsv1.2 -fsSL -A "fractalpus-blood-bootstrap/1.0" -o "$_dest_file" "$_url"; then
            return 0
        fi
        rm -f "$_dest_file"
    elif command -v wget >/dev/null 2>&1; then
        if wget --https-only -q -U "fractalpus-blood-bootstrap/1.0" -O "$_dest_file" "$_url"; then
            return 0
        fi
        rm -f "$_dest_file"
    fi

    if command -v gh >/dev/null 2>&1 && [ -n "$_repo" ] && [ -n "$_tag" ]; then
        _ddir=$(dirname -- "$_dest_file")
        if gh release download "$_tag" --repo "$_repo" --pattern "$_aname" --dir "$_ddir" --clobber >/dev/null 2>&1 && [ -f "$_dest_file" ]; then
            return 0
        fi
        rm -f "$_dest_file"
    fi

    printf 'HTTPS download failed for %s\n' "$_url" >&2
    return 1
}

validate_extracted_layout() {
    _stage="$1"
    _bin_rel="$2"
    _std_rel="$3"

    if [ ! -f "$_stage/$_bin_rel" ]; then
        _count=0
        _only=""
        for _child in "$_stage"/*; do
            [ -e "$_child" ] || continue
            _count=$((_count + 1))
            _only="$_child"
        done
        if [ "$_count" -eq 1 ] && [ -d "$_only" ] && [ -f "$_only/$_bin_rel" ] && [ -d "$_only/$_std_rel" ]; then
            for _item in "$_only"/*; do
                [ -e "$_item" ] || continue
                mv "$_item" "$_stage/"
            done
            rmdir "$_only"
        fi
    fi

    if [ ! -f "$_stage/$_bin_rel" ]; then
        printf 'Expected Blood binary not found after extraction: %s\n' "$_bin_rel" >&2
        return 1
    fi
    chmod +x "$_stage/$_bin_rel" 2>/dev/null || true

    if [ ! -d "$_stage/$_std_rel" ]; then
        printf 'Expected std-store directory not found after extraction: %s\n' "$_std_rel" >&2
        return 1
    fi

    if [ ! -f "$_stage/$_std_rel/sysroot.k2" ]; then
        if [ ! -d "$_stage/$_std_rel/k2-std" ] || [ -z "$(ls -A "$_stage/$_std_rel/k2-std" 2>/dev/null)" ]; then
            printf 'std-store at %s is empty or missing sysroot.k2 / k2-std/\n' "$_std_rel" >&2
            return 1
        fi
    fi
    return 0
}

install_cmd() {
    _dest="$1"
    _plat_in="$2"
    _archive="$3"
    _lockfile="$4"
    _checksums="$5"
    _cache_dir="$6"
    _verify_only="$7"
    _skip_ver="$8"
    _as_json="$9"

    if [ -n "$_plat_in" ]; then
        _plat=$(validate_platform "$_plat_in") || {
            emit_simple "install" "false" "Unsupported or unpinned platform: $_plat_in" "$_as_json"
            return 1
        }
    else
        _plat=$(detect_platform) || {
            emit_simple "install" "false" "Unsupported host platform" "$_as_json"
            return 1
        }
    fi

    if [ ! -f "$_lockfile" ]; then
        emit_simple "install" "false" "Lockfile not found: $_lockfile" "$_as_json"
        return 1
    fi

    _aname=$(lockfile_get_platform_field "$_lockfile" "$_plat" "archive")
    _bin_rel=$(lockfile_get_platform_field "$_lockfile" "$_plat" "binary_relpath")
    _std_rel=$(lockfile_get_platform_field "$_lockfile" "$_plat" "std_store_relpath")
    _url=$(lockfile_get_platform_field "$_lockfile" "$_plat" "url")
    _repo=$(lockfile_get_top "$_lockfile" "repo")
    _tag=$(lockfile_get_top "$_lockfile" "tag")
    _pinned_ver=$(read_pinned_version "$_lockfile")

    [ -n "$_bin_rel" ] || _bin_rel="blood"
    [ -n "$_std_rel" ] || _std_rel="std-store"
    if [ -z "$_aname" ]; then
        emit_simple "install" "false" "Platform '$_plat' not found in lockfile" "$_as_json"
        return 1
    fi

    if [ "$_verify_only" = "1" ] && [ -z "$_archive" ]; then
        if [ ! -f "$_dest/$_bin_rel" ]; then
            emit_simple "install" "false" "Blood binary not found at $_dest/$_bin_rel" "$_as_json"
            return 1
        fi
        if [ ! -d "$_dest/$_std_rel" ]; then
            emit_simple "install" "false" "Blood std-store not found at $_dest/$_std_rel" "$_as_json"
            return 1
        fi
        if [ "$_skip_ver" != "1" ]; then
            _vout=$("$_dest/$_bin_rel" --version 2>&1) || {
                emit_simple "install" "false" "Blood binary failed --version check" "$_as_json"
                return 1
            }
            case "$_vout" in
                *"$_pinned_ver"*) ;;
                *)
                    emit_simple "install" "false" "Blood version mismatch: expected $_pinned_ver, got $_vout" "$_as_json"
                    return 1
                    ;;
            esac
        fi
        _extra=$(printf ',\n  "platform": "%s",\n  "blood_bin": "%s",\n  "std_store": "%s",\n  "version": "%s"' \
            "$(json_escape "$_plat")" "$(json_escape "$_dest/$_bin_rel")" "$(json_escape "$_dest/$_std_rel")" "$(json_escape "$_pinned_ver")")
        emit_simple "install" "true" "Verified installed Blood ($_plat) at $_dest" "$_as_json" "$_extra"
        return 0
    fi

    _tmp_dl=""
    _dl_file=""
    _stage=""
    _cleanup() {
        [ -n "${_stage:-}" ] && [ -d "$_stage" ] && rm -rf "$_stage"
        [ -n "${_tmp_dl:-}" ] && [ -d "$_tmp_dl" ] && rm -rf "$_tmp_dl"
    }
    trap _cleanup EXIT INT TERM

    _local_archive="$_archive"
    if [ -z "$_local_archive" ]; then
        if [ -n "$_cache_dir" ]; then
            mkdir -p "$_cache_dir"
            _local_archive="${_cache_dir%/}/$_aname"
            if [ ! -f "$_local_archive" ]; then
                _dl_file="$_local_archive"
                if ! download_https_archive "$_url" "$_local_archive" "$_repo" "$_tag" "$_aname"; then
                    emit_simple "install" "false" "Failed to download $_url" "$_as_json"
                    return 1
                fi
            fi
        else
            _tmp_dl=$(mktemp -d "${TMPDIR:-/tmp}/blood-dl-XXXXXX")
            _local_archive="$_tmp_dl/$_aname"
            _dl_file="$_local_archive"
            if ! download_https_archive "$_url" "$_local_archive" "$_repo" "$_tag" "$_aname"; then
                emit_simple "install" "false" "Failed to download $_url" "$_as_json"
                return 1
            fi
        fi
    fi

    if ! verify_archive_cmd "$_local_archive" "$_plat" "$_lockfile" "$_checksums" "0" >/dev/null 2>&1; then
        # Fail closed and delete corrupt downloaded file immediately
        [ -n "$_dl_file" ] && rm -f "$_dl_file"
        emit_simple "install" "false" "SHA-256 verification failed for $_local_archive" "$_as_json"
        return 1
    fi
    _sha=$(compute_sha256 "$_local_archive")

    if [ "$_verify_only" = "1" ]; then
        _extra=$(printf ',\n  "platform": "%s",\n  "sha256": "%s",\n  "version": "%s"' \
            "$(json_escape "$_plat")" "$_sha" "$(json_escape "$_pinned_ver")")
        emit_simple "install" "true" "Verify-only passed for $_aname ($_sha)" "$_as_json" "$_extra"
        return 0
    fi

    _dest_parent=$(dirname -- "$_dest")
    mkdir -p "$_dest_parent"
    _dest_parent_abs=$(CDPATH= cd -- "$_dest_parent" && pwd)
    _dest_abs="$_dest_parent_abs/$(basename -- "$_dest")"
    _stage=$(mktemp -d "$_dest_parent_abs/.blood-stage-XXXXXX")

    case "$_local_archive" in
        *.tar.gz|*.tgz|*.tar)
            if ! extract_tar_safely "$_local_archive" "$_stage"; then
                emit_simple "install" "false" "Safe tar extraction failed (rejected unsafe entry)" "$_as_json"
                return 1
            fi
            ;;
        *.zip)
            if ! extract_zip_safely "$_local_archive" "$_stage"; then
                emit_simple "install" "false" "Safe zip extraction failed (rejected unsafe entry)" "$_as_json"
                return 1
            fi
            ;;
        *)
            emit_simple "install" "false" "Unsupported archive format: $_local_archive" "$_as_json"
            return 1
            ;;
    esac

    if ! validate_extracted_layout "$_stage" "$_bin_rel" "$_std_rel"; then
        emit_simple "install" "false" "Extracted toolchain layout validation failed" "$_as_json"
        return 1
    fi

    _host_plat=$(detect_platform 2>/dev/null || true)
    if [ "$_skip_ver" != "1" ] && [ "$_host_plat" = "$_plat" ]; then
        _vout=$("$_stage/$_bin_rel" --version 2>&1) || {
            emit_simple "install" "false" "Extracted Blood binary failed --version check" "$_as_json"
            return 1
        }
        case "$_vout" in
            *"$_pinned_ver"*) ;;
            *)
                emit_simple "install" "false" "Extracted Blood version mismatch: expected $_pinned_ver, got $_vout" "$_as_json"
                return 1
                ;;
        esac
    fi

    # Atomic swap into install prefix
    _backup=""
    if [ -e "$_dest_abs" ]; then
        _backup="$_dest_parent_abs/.blood-backup-$$-$(date +%s)"
        mv "$_dest_abs" "$_backup"
    fi
    if ! mv "$_stage" "$_dest_abs"; then
        if [ -n "$_backup" ] && [ -e "$_backup" ] && [ ! -e "$_dest_abs" ]; then
            mv "$_backup" "$_dest_abs" || true
        fi
        emit_simple "install" "false" "Atomic swap into $_dest_abs failed" "$_as_json"
        return 1
    fi
    _stage=""
    if [ -n "$_backup" ] && [ -e "$_backup" ]; then
        rm -rf "$_backup"
    fi

    _extra=$(printf ',\n  "platform": "%s",\n  "dest": "%s",\n  "blood_bin": "%s",\n  "std_store": "%s",\n  "version": "%s",\n  "sha256": "%s"' \
        "$(json_escape "$_plat")" \
        "$(json_escape "$_dest_abs")" \
        "$(json_escape "$_dest_abs/$_bin_rel")" \
        "$(json_escape "$_dest_abs/$_std_rel")" \
        "$(json_escape "$_pinned_ver")" \
        "$_sha")
    emit_simple "install" "true" "Installed Blood ($_plat) into $_dest_abs" "$_as_json" "$_extra"
    return 0
}

resolve_blood_bin() {
    if [ -n "${1:-}" ]; then
        printf '%s' "$1"
        return 0
    fi
    if [ -n "${BLOOD_BIN:-}" ]; then
        printf '%s' "$BLOOD_BIN"
        return 0
    fi
    command -v blood 2>/dev/null || true
}

preflight_cmd() {
    _bin_in="$1"
    _ws="$2"
    _db_dir="$3"
    _slot="$4"
    _lockfile="$5"
    _as_json="$6"

    _all_ok="true"
    _clang_status="fail"
    if command -v clang >/dev/null 2>&1; then
        _clang_ver=$(clang --version 2>&1 | awk '
            /[Cc]lang version [0-9]+\.[0-9]+/ {
                match($0, /[0-9]+\.[0-9]+(\.[0-9]+)?/)
                print substr($0, RSTART, RLENGTH)
                exit 0
            }
        ')
        _clang_major=$(printf '%s' "$_clang_ver" | awk -F. '{print $1}')
        if [ -n "$_clang_major" ] && [ "$_clang_major" -ge 16 ] 2>/dev/null; then
            _clang_status="ok"
        fi
    fi
    [ "$_clang_status" = "ok" ] || _all_ok="false"

    _resolved=$(resolve_blood_bin "$_bin_in")
    _expected_ver=$(read_pinned_version "$_lockfile")
    _ver_status="fail"
    _chk_status="skipped"

    if [ -n "$_resolved" ]; then
        _vout=$("$_resolved" --version 2>&1) || _vout=""
        case "$_vout" in
            *"$_expected_ver"*) _ver_status="ok" ;;
            *) _ver_status="fail"; _all_ok="false" ;;
        esac

        _tmp_ws=""
        _tmp_db=""
        _pf_cleanup() {
            [ -n "${_tmp_ws:-}" ] && [ -d "$_tmp_ws" ] && rm -rf "$_tmp_ws"
            [ -n "${_tmp_db:-}" ] && [ -d "$_tmp_db" ] && rm -rf "$_tmp_db"
        }
        trap _pf_cleanup EXIT INT TERM

        if [ -n "$_slot" ]; then
            _iso_db=$(resolve_isolated_db "$_slot" "$_db_dir") || {
                emit_simple "preflight" "false" "Invalid worker slot: $_slot" "$_as_json"
                return 1
            }
        elif [ -n "$_db_dir" ]; then
            _iso_db="${_db_dir%/}/preflight"
        else
            _tmp_db=$(mktemp -d "${TMPDIR:-/tmp}/blood-preflight-db-XXXXXX")
            _iso_db="$_tmp_db/preflight"
        fi
        mkdir -p "$(dirname -- "$_iso_db")"

        if [ -n "$_ws" ]; then
            _check_cwd="$_ws"
        else
            _tmp_ws=$(mktemp -d "${TMPDIR:-/tmp}/blood-preflight-ws-XXXXXX")
            mkdir -p "$_tmp_ws/src"
            printf 'Package { name: "preflight_probe", version: "0.1.0", caps: [] }\n' > "$_tmp_ws/package.blood"
            printf 'pub fn probe() -> i32 { 0 }\n' > "$_tmp_ws/src/lib.blood"
            _check_cwd="$_tmp_ws"
        fi

        _lock_cwd=""
        if [ -f "$_check_cwd/package.lock" ]; then
            _lock_cwd="$_check_cwd"
        elif [ -f "$(dirname -- "$_check_cwd")/package.lock" ]; then
            _lock_cwd="$(dirname -- "$_check_cwd")"
        fi

        _fetch_ok="true"
        if [ -n "$_lock_cwd" ]; then
            if ! (cd "$_lock_cwd" && "$_resolved" pkg fetch >/dev/null 2>&1); then
                _fetch_ok="false"
                _chk_status="fail"
                _all_ok="false"
            fi
        fi

        if [ "$_fetch_ok" = "true" ]; then
            if (cd "$_check_cwd" && "$_resolved" check --db "$_iso_db" >/dev/null 2>&1); then
                _chk_status="ok"
            else
                _chk_status="fail"
                _all_ok="false"
            fi
        fi
    else
        _all_ok="false"
    fi

    _extra=$(printf ',\n  "checks": {\n    "vcruntime": {"status": "not_applicable"},\n    "clang": {"status": "%s"},\n    "blood_version": {"status": "%s", "expected": "%s"},\n    "blood_check": {"status": "%s"}\n  }' \
        "$_clang_status" "$_ver_status" "$(json_escape "$_expected_ver")" "$_chk_status")
    if [ "$_all_ok" = "true" ]; then
        emit_simple "preflight" "true" "Preflight passed" "$_as_json" "$_extra"
        return 0
    else
        emit_simple "preflight" "false" "Preflight failed" "$_as_json" "$_extra"
        return 1
    fi
}

print_env_cmd() {
    _dest="$1"
    _bin_in="$2"
    _plat_in="$3"
    _db_dir="$4"
    _slot="$5"
    _lockfile="$6"
    _gh_env="$7"
    _as_json="$8"

    if [ -n "$_plat_in" ]; then
        _plat=$(validate_platform "$_plat_in") || {
            emit_simple "print-env" "false" "Unsupported or unpinned platform: $_plat_in" "$_as_json"
            return 1
        }
    else
        _plat=$(detect_platform) || {
            emit_simple "print-env" "false" "Unsupported host platform" "$_as_json"
            return 1
        }
    fi

    _bin_rel=$(lockfile_get_platform_field "$_lockfile" "$_plat" "binary_relpath")
    _std_rel=$(lockfile_get_platform_field "$_lockfile" "$_plat" "std_store_relpath")
    [ -n "$_bin_rel" ] || _bin_rel="blood"
    [ -n "$_std_rel" ] || _std_rel="std-store"
    _ver=$(read_pinned_version "$_lockfile")

    _blood_bin=""
    _std_store=""
    if [ -n "$_dest" ]; then
        _blood_bin="${_dest%/}/$_bin_rel"
        _std_store="${_dest%/}/$_std_rel"
    else
        _blood_bin=$(resolve_blood_bin "$_bin_in")
    fi

    _iso_db=""
    if [ -n "$_slot" ]; then
        _iso_db=$(resolve_isolated_db "$_slot" "$_db_dir") || {
            emit_simple "print-env" "false" "Unsafe worker_slot: $_slot" "$_as_json"
            return 1
        }
    elif [ -n "$_db_dir" ]; then
        _iso_db="$_db_dir"
    fi

    if [ "$_gh_env" = "1" ] && [ -n "$_blood_bin" ]; then
        if [ -n "${GITHUB_ENV:-}" ]; then
            printf 'BLOOD_BIN=%s\n' "$_blood_bin" >> "$GITHUB_ENV"
            [ -n "$_std_store" ] && printf 'BLOOD_STD_STORE=%s\n' "$_std_store" >> "$GITHUB_ENV"
        fi
        if [ -n "${GITHUB_PATH:-}" ]; then
            printf '%s\n' "$(dirname -- "$_blood_bin")" >> "$GITHUB_PATH"
        fi
    fi

    if [ "$_as_json" = "1" ]; then
        _extra=$(printf ',\n  "platform": "%s",\n  "version": "%s",\n  "blood_bin": "%s",\n  "std_store": "%s",\n  "blood_db": "%s"' \
            "$(json_escape "$_plat")" "$(json_escape "$_ver")" "$(json_escape "$_blood_bin")" "$(json_escape "$_std_store")" "$(json_escape "$_iso_db")")
        emit_simple "print-env" "true" "Resolved Blood environment for $_plat ($_ver)" "1" "$_extra"
    else
        [ -n "$_blood_bin" ] && printf 'BLOOD_BIN=%s\n' "$_blood_bin"
        [ -n "$_std_store" ] && printf 'BLOOD_STD_STORE=%s\n' "$_std_store"
        printf 'BLOOD_VERSION=%s\n' "$_ver"
        printf 'BLOOD_PLATFORM=%s\n' "$_plat"
        [ -n "$_iso_db" ] && printf 'BLOOD_DB=%s\n' "$_iso_db"
    fi
    return 0
}

cache_prune_cmd() {
    _bin_in="$1"
    _max_gb="$2"
    _dry_run="$3"
    _as_json="$4"

    _resolved=$(resolve_blood_bin "$_bin_in")
    if [ -z "$_resolved" ]; then
        emit_simple "cache-prune" "false" "blood binary not found (pass --blood-bin, set BLOOD_BIN, or add to PATH)" "$_as_json"
        return 1
    fi

    set -- cache prune
    if [ -n "$_max_gb" ]; then
        set -- "$@" --max-gb "$_max_gb"
    fi
    if [ "$_dry_run" = "1" ]; then
        set -- "$@" --dry-run
    fi

    if "$_resolved" "$@" >/dev/null 2>&1; then
        emit_simple "cache-prune" "true" "Cache prune succeeded" "$_as_json"
        return 0
    else
        emit_simple "cache-prune" "false" "Cache prune failed" "$_as_json"
        return 1
    fi
}

hazard_scan_cmd() {
    _root="$1"
    _as_json="$2"
    _count=0
    _fsub="doc""tor"

    if [ -d "$_root" ]; then
        # Check kernel/package.blood caps: []
        if [ -d "$_root/kernel" ]; then
            if [ ! -f "$_root/kernel/package.blood" ]; then
                _count=$((_count + 1))
            elif ! grep -Eq 'caps[[:space:]]*:[[:space:]]*\[[[:space:]]*\]' "$_root/kernel/package.blood"; then
                _count=$((_count + 1))
            fi
        fi

        # Scan .blood files for std.Unsafe in non-FFI crates and unaudited crypto
        for _crate in kernel hooks bus_comms autopilot cli; do
            if [ -d "$_root/$_crate" ]; then
                _hits=$(find "$_root/$_crate" -type f -name '*.blood' -exec awk '
                    {
                        sub(/\/\/.*/, "")
                        if ($0 ~ /std\.Unsafe/) print FILENAME ":" FNR
                    }
                ' {} + 2>/dev/null | wc -l | tr -d ' ')
                _count=$((_count + _hits))
            fi
        done

        # Scan shell/CI scripts for forbidden subcommand invocation
        _dhits=$(find "$_root" -type f \( -name '*.sh' -o -name '*.ps1' -o -name '*.yml' -o -name '*.yaml' \) -exec awk -v subc="$_fsub" '
            /^[[:space:]]*#/ { next }
            {
                sub(/#.*/, "")
                if (tolower($0) ~ "(^|[[:space:];&|(])(blood(\\.exe)?|\"?\\$\\{?blood_bin\\}?\"?)[[:space:]]+" subc "([^a-z0-9_]|$)") {
                    print FILENAME ":" FNR
                }
            }
        ' {} + 2>/dev/null | wc -l | tr -d ' ')
        _count=$((_count + _dhits))
    fi

    _extra=$(printf ',\n  "root": "%s",\n  "finding_count": %s' "$(json_escape "$_root")" "$_count")
    if [ "$_count" -eq 0 ]; then
        emit_simple "hazard-scan" "true" "No hazards detected" "$_as_json" "$_extra"
        return 0
    else
        emit_simple "hazard-scan" "false" "Detected $_count hazard(s)" "$_as_json" "$_extra"
        return 1
    fi
}

usage() {
    cat <<'EOF'
Usage: bootstrap_blood.sh <subcommand> [options]

Subcommands:
  verify-archive  Verify archive SHA-256 against toolchain.lock.json and SHA256SUMS.txt
  install         Download/verify/extract pinned Blood toolchain atomically
  preflight       Run host and Blood toolchain preflight checks
  print-env       Emit resolved Blood toolchain environment paths
  cache-prune     Prune Blood compiler cache
  hazard-scan     Scan Blood sources and CI scripts for safety hazards
  isolated-db     Resolve a safe per-worker isolated Blood --db directory path

Top-level shorthand flags:
  --verify-only   Verify archive or installed toolchain without mutating destination
  --print-env     Print resolved Blood environment variables
  --preflight     Run preflight checks
  --help, -h      Show this help message
EOF
}

if [ "$#" -eq 0 ]; then
    usage
    exit 2
fi

SUBCMD=""
case "$1" in
    -*) ;;
    *) SUBCMD="$1"; shift ;;
esac

OPT_ARCHIVE=""
OPT_PLATFORM=""
OPT_DEST=""
OPT_LOCKFILE="$DEFAULT_LOCKFILE"
OPT_CHECKSUMS="$DEFAULT_CHECKSUMS"
OPT_CACHE_DIR=""
OPT_BLOOD_BIN=""
OPT_WORKSPACE=""
OPT_DB_DIR=""
OPT_WORKER_SLOT=""
OPT_MAX_GB=""
OPT_ROOT="fractalpus-native"
OPT_DRY_RUN="0"
OPT_VERIFY_ONLY="0"
OPT_PRINT_ENV="0"
OPT_PREFLIGHT="0"
OPT_GH_ENV="0"
OPT_SKIP_VER="0"
OPT_JSON="0"

while [ "$#" -gt 0 ]; do
    case "$1" in
        --help|-h) usage; exit 0 ;;
        --json) OPT_JSON="1" ;;
        --dry-run) OPT_DRY_RUN="1" ;;
        --verify-only) OPT_VERIFY_ONLY="1" ;;
        --print-env) OPT_PRINT_ENV="1" ;;
        --preflight) OPT_PREFLIGHT="1" ;;
        --github-env) OPT_GH_ENV="1" ;;
        --skip-version-check) OPT_SKIP_VER="1" ;;
        --archive) shift; OPT_ARCHIVE="${1:?Missing value for --archive}" ;;
        --platform) shift; OPT_PLATFORM="${1:?Missing value for --platform}" ;;
        --dest|--install-dir) shift; OPT_DEST="${1:?Missing value for --dest}" ;;
        --lockfile) shift; OPT_LOCKFILE="${1:?Missing value for --lockfile}" ;;
        --checksums) shift; OPT_CHECKSUMS="${1:?Missing value for --checksums}" ;;
        --cache-dir) shift; OPT_CACHE_DIR="${1:?Missing value for --cache-dir}" ;;
        --blood-bin) shift; OPT_BLOOD_BIN="${1:?Missing value for --blood-bin}" ;;
        --workspace) shift; OPT_WORKSPACE="${1:?Missing value for --workspace}" ;;
        --db-dir) shift; OPT_DB_DIR="${1:?Missing value for --db-dir}" ;;
        --worker-slot|--isolated-db) shift; OPT_WORKER_SLOT="${1:?Missing value for --worker-slot}" ;;
        --max-gb) shift; OPT_MAX_GB="${1:?Missing value for --max-gb}" ;;
        --root) shift; OPT_ROOT="${1:?Missing value for --root}" ;;
        --workflow|--scripts) shift ;;
        *)
            emit_simple "bootstrap_blood" "false" "Unknown argument: $1" "$OPT_JSON"
            exit 2
            ;;
    esac
    shift
done

if [ -z "$SUBCMD" ]; then
    if [ "$OPT_PRINT_ENV" = "1" ]; then
        SUBCMD="print-env"
    elif [ "$OPT_PREFLIGHT" = "1" ]; then
        SUBCMD="preflight"
    elif [ "$OPT_VERIFY_ONLY" = "1" ]; then
        if [ -n "$OPT_ARCHIVE" ] && [ -z "$OPT_DEST" ]; then
            SUBCMD="verify-archive"
        else
            SUBCMD="install"
        fi
    elif [ -n "$OPT_WORKER_SLOT" ] && [ -z "$OPT_DEST" ]; then
        SUBCMD="isolated-db"
    else
        usage
        exit 2
    fi
fi

case "$SUBCMD" in
    verify-archive)
        if [ -z "$OPT_ARCHIVE" ]; then
            emit_simple "verify-archive" "false" "--archive is required" "$OPT_JSON"
            exit 1
        fi
        verify_archive_cmd "$OPT_ARCHIVE" "$OPT_PLATFORM" "$OPT_LOCKFILE" "$OPT_CHECKSUMS" "$OPT_JSON"
        ;;
    install)
        if [ -z "$OPT_DEST" ] && [ "$OPT_VERIFY_ONLY" != "1" ]; then
            emit_simple "install" "false" "--dest (or --install-dir) is required" "$OPT_JSON"
            exit 1
        fi
        install_cmd "$OPT_DEST" "$OPT_PLATFORM" "$OPT_ARCHIVE" "$OPT_LOCKFILE" "$OPT_CHECKSUMS" "$OPT_CACHE_DIR" "$OPT_VERIFY_ONLY" "$OPT_SKIP_VER" "$OPT_JSON"
        ;;
    preflight)
        preflight_cmd "$OPT_BLOOD_BIN" "$OPT_WORKSPACE" "$OPT_DB_DIR" "$OPT_WORKER_SLOT" "$OPT_LOCKFILE" "$OPT_JSON"
        ;;
    print-env)
        print_env_cmd "$OPT_DEST" "$OPT_BLOOD_BIN" "$OPT_PLATFORM" "$OPT_DB_DIR" "$OPT_WORKER_SLOT" "$OPT_LOCKFILE" "$OPT_GH_ENV" "$OPT_JSON"
        ;;
    cache-prune)
        cache_prune_cmd "$OPT_BLOOD_BIN" "$OPT_MAX_GB" "$OPT_DRY_RUN" "$OPT_JSON"
        ;;
    hazard-scan)
        hazard_scan_cmd "$OPT_ROOT" "$OPT_JSON"
        ;;
    isolated-db)
        _db=$(resolve_isolated_db "$OPT_WORKER_SLOT" "$OPT_DB_DIR") || {
            emit_simple "isolated-db" "false" "Unsafe worker_slot: $OPT_WORKER_SLOT" "$OPT_JSON"
            exit 1
        }
        _extra=$(printf ',\n  "worker_slot": "%s",\n  "blood_db": "%s"' "$(json_escape "$OPT_WORKER_SLOT")" "$(json_escape "$_db")")
        emit_simple "isolated-db" "true" "$_db" "$OPT_JSON" "$_extra"
        ;;
    *)
        emit_simple "bootstrap_blood" "false" "Unknown subcommand: $SUBCMD" "$OPT_JSON"
        exit 2
        ;;
esac
