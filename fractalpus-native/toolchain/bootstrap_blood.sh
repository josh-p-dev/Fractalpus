#!/bin/sh
# Zero-Python Blood toolchain bootstrapper, verifier, preflight, cache-prune, hazard-scan, and upgrade-diff CLI.
# POSIX sh compatible (dash / Bash 3.2+ / Linux / macOS / Git Bash). Zero Python, zero jq, older-mawk safe.

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
DEFAULT_LOCKFILE="$SCRIPT_DIR/toolchain.lock.json"
DEFAULT_CHECKSUMS="$SCRIPT_DIR/SHA256SUMS.txt"
DEFAULT_VERSION_FILE="$SCRIPT_DIR/BLOOD_VERSION"

json_escape() {
    printf '%s' "$1" | LC_ALL=C awk '
        BEGIN {
            ORS = ""
            for (i = 1; i < 32; i++) {
                ch = sprintf("%c", i)
                if (i == 8) esc[ch] = "\\b"
                else if (i == 9) esc[ch] = "\\t"
                else if (i == 10) esc[ch] = "\\n"
                else if (i == 12) esc[ch] = "\\f"
                else if (i == 13) esc[ch] = "\\r"
                else esc[ch] = sprintf("\\u%04x", i)
            }
            esc["\\"] = "\\\\"
            esc["\""] = "\\\""
        }
        {
            if (NR > 1) printf "\\n"
            n = length($0)
            for (j = 1; j <= n; j++) {
                c = substr($0, j, 1)
                if (c in esc) printf "%s", esc[c]
                else printf "%s", c
            }
        }
    '
}

emit_simple() {
    _es_cmd="$1"
    _es_ok="$2"
    _es_msg="$3"
    _es_json="$4"
    _es_extra="${5:-}"
    if [ "$_es_json" = "1" ]; then
        if [ "$_es_ok" = "true" ]; then
            printf '{\n  "command": "%s",\n  "ok": true,\n  "message": "%s"%s\n}\n' \
                "$(json_escape "$_es_cmd")" "$(json_escape "$_es_msg")" "$_es_extra"
        else
            printf '{\n  "command": "%s",\n  "ok": false,\n  "error": "%s"%s\n}\n' \
                "$(json_escape "$_es_cmd")" "$(json_escape "$_es_msg")" "$_es_extra"
        fi
    else
        if [ "$_es_ok" = "true" ]; then
            printf '[OK] %s: %s\n' "$_es_cmd" "$_es_msg"
        else
            printf '[FAIL] %s: %s\n' "$_es_cmd" "$_es_msg"
        fi
    fi
}

fail_usage() {
    _fu_cmd="$1"
    _fu_msg="$2"
    _fu_json="$3"
    emit_simple "$_fu_cmd" "false" "$_fu_msg" "$_fu_json"
    exit 2
}

proc_tree_pids() {
    _kpt_root="$1"
    # Git Bash ps uses PID/PPID as the first two columns of ps -e.
    _kpt_ps=$(ps -eo pid=,ppid= 2>/dev/null || ps -e 2>/dev/null) || return 1
    printf '%s\n' "$_kpt_ps" | awk -v root="$_kpt_root" '
        $1 ~ /^[0-9]+$/ && $2 ~ /^[0-9]+$/ { ppid[$1] = $2 }
        END {
            seen[root] = 1
            do {
                changed = 0
                for (p in ppid) {
                    if (!(p in seen) && (ppid[p] in seen)) {
                        seen[p] = 1
                        changed = 1
                    }
                }
            } while (changed)
            for (p in seen) if (p != root) print p
            print root
        }
    '
}

run_with_timeout() {
    _rwt_secs="$1"
    shift
    # MSYS/Git Bash process-group signaling in GNU timeout can race child
    # startup and leave descendants holding pipes; use explicit tree tracking.
    _rwt_uname=$(uname -s 2>/dev/null || true)
    case "$_rwt_uname" in
        MINGW*|MSYS*|CYGWIN*) ;;
        *)
            for _rwt_tool in timeout gtimeout; do
                if command -v "$_rwt_tool" >/dev/null 2>&1 &&
                    "$_rwt_tool" -k 1 1 true >/dev/null 2>&1; then
                    # GNU timeout cancels -k when its direct child exits on TERM.
                    # Keep that child alive through the grace period so the whole
                    # group receives KILL (including timeout itself, status 137).
                    _rwt_rc=0
                    "$_rwt_tool" -k 1 "$_rwt_secs" sh -c 'trap "sleep 2" TERM; "$@"' sh "$@" || _rwt_rc=$?
                    if [ "$_rwt_rc" -eq 137 ]; then return 124; fi
                    return "$_rwt_rc"
                fi
            done
            ;;
    esac
    _rwt_flag=$(mktemp "${TMPDIR:-/tmp}/blood-rwt-XXXXXX") || return 1
    rm -f "$_rwt_flag"
    _rwt_has_setsid="0"
    if command -v setsid >/dev/null 2>&1; then
        _rwt_has_setsid="1"
        setsid "$@" &
    else
        "$@" &
    fi
    _rwt_cmd_pid=$!
    (
        trap 'if [ ! -f "$_rwt_flag" ]; then kill "${_rwt_sp:-}" 2>/dev/null || true; exit 0; fi' TERM INT HUP
        sleep "$_rwt_secs" &
        _rwt_sp=$!
        wait "$_rwt_sp" 2>/dev/null || true
        if kill -0 "$_rwt_cmd_pid" 2>/dev/null; then
            : > "$_rwt_flag"
            # Snapshot before TERM reparents descendants, then refresh before
            # KILL in case a child spawned during the TERM grace window.
            _rwt_pids=$(proc_tree_pids "$_rwt_cmd_pid") || _rwt_pids=$_rwt_cmd_pid
            for _rwt_sig in TERM KILL; do
                if [ "$_rwt_sig" = KILL ]; then
                    _rwt_pids2=$(proc_tree_pids "$_rwt_cmd_pid" 2>/dev/null || true)
                    _rwt_pids=$(printf '%s\n%s\n' "$_rwt_pids" "$_rwt_pids2" | awk 'NF && !seen[$1]++')
                fi
                if [ "$_rwt_has_setsid" = "1" ]; then
                    kill "-$_rwt_sig" -"$_rwt_cmd_pid" 2>/dev/null || true
                fi
                for _rwt_pid in $_rwt_pids; do
                    kill "-$_rwt_sig" "$_rwt_pid" 2>/dev/null || true
                done
                if [ "$_rwt_sig" = TERM ]; then sleep 1 || true; fi
            done
        fi
    ) </dev/null >/dev/null 2>&1 &
    _rwt_wd_pid=$!
    _rwt_rc=0
    wait "$_rwt_cmd_pid" || _rwt_rc=$?
    if [ ! -f "$_rwt_flag" ]; then
        kill "$_rwt_wd_pid" 2>/dev/null || true
    fi
    wait "$_rwt_wd_pid" 2>/dev/null || true
    if [ -f "$_rwt_flag" ]; then
        rm -f "$_rwt_flag"
        return 124
    fi
    return "$_rwt_rc"
}

canonicalize_path() {
    _cp_in="$1"
    if [ -z "$_cp_in" ]; then
        return 1
    fi
    if [ -d "$_cp_in" ]; then
        (CDPATH= cd -- "$_cp_in" && pwd -P)
        return $?
    fi
    _cp_cur="$_cp_in"
    _cp_tail=""
    while [ ! -d "$_cp_cur" ]; do
        _cp_base=$(basename -- "$_cp_cur")
        _cp_parent=$(dirname -- "$_cp_cur")
        if [ -z "$_cp_tail" ]; then
            _cp_tail="$_cp_base"
        else
            _cp_tail="$_cp_base/$_cp_tail"
        fi
        if [ "$_cp_parent" = "$_cp_cur" ]; then
            break
        fi
        _cp_cur="$_cp_parent"
    done
    if [ -d "$_cp_cur" ]; then
        _cp_root=$(CDPATH= cd -- "$_cp_cur" && pwd -P) || return 1
        if [ -n "$_cp_tail" ]; then
            printf '%s/%s' "${_cp_root%/}" "$_cp_tail"
        else
            printf '%s' "$_cp_root"
        fi
        return 0
    fi
    return 1
}

detect_platform() {
    _dp_sys=$(uname -s | tr '[:upper:]' '[:lower:]')
    _dp_mach=$(uname -m | tr '[:upper:]' '[:lower:]')

    case "$_dp_mach" in
        x86_64|amd64|x64) _dp_arch="x86_64" ;;
        aarch64|arm64) _dp_arch="arm64" ;;
        *)
            printf 'Unsupported CPU architecture: %s\n' "$_dp_mach" >&2
            return 1
            ;;
    esac

    case "$_dp_sys" in
        linux*) _dp_plat="linux-$_dp_arch" ;;
        darwin*) _dp_plat="macos-$_dp_arch" ;;
        mingw*|msys*|cygwin*) _dp_plat="windows-$_dp_arch" ;;
        *)
            printf 'Unsupported operating system: %s\n' "$_dp_sys" >&2
            return 1
            ;;
    esac

    validate_platform "$_dp_plat"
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
    _cs_file="$1"
    if command -v sha256sum >/dev/null 2>&1; then
        _cs_out=$(sha256sum "$_cs_file") || return 1
        printf '%s\n' "$_cs_out" | awk '{print tolower($1)}'
    elif command -v shasum >/dev/null 2>&1; then
        _cs_out=$(shasum -a 256 "$_cs_file") || return 1
        printf '%s\n' "$_cs_out" | awk '{print tolower($1)}'
    elif command -v openssl >/dev/null 2>&1; then
        _cs_out=$(openssl dgst -sha256 "$_cs_file") || return 1
        printf '%s\n' "$_cs_out" | awk '{print tolower($NF)}'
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

# Character-level POSIX awk JSON parser for toolchain.lock.json (supports compact JSON, escapes, and {}/[] in strings).
# Modes:
#   validate              -> exits 0 iff valid JSON object with "platforms" object
#   top <key>             -> prints top-level string value (exit 2 if absent, exit 1 if invalid JSON)
#   has-platform <plat>   -> exits 0 iff platforms.<plat> is an object
#   platform <plat> <fld> -> prints platforms.<plat>.<fld> string value (exit 2 if absent, exit 1 if invalid JSON)
lockfile_query() {
    _lq_file="$1"
    _lq_mode="$2"
    _lq_arg1="${3:-}"
    _lq_arg2="${4:-}"
    if [ ! -f "$_lq_file" ]; then
        return 1
    fi
    LC_ALL=C awk -v mode="$_lq_mode" -v arg1="$_lq_arg1" -v arg2="$_lq_arg2" '
        BEGIN {
            for (ci = 1; ci < 32; ci++) ctrl[sprintf("%c", ci)] = 1
        }
        function fail_json() {
            parse_err = 1
            return 0
        }
        function skip_ws(   c) {
            while (pos <= slen) {
                c = substr(src, pos, 1)
                if (c == " " || c == "\t" || c == "\r" || c == "\n") pos++
                else break
            }
        }
        function hex_val(ch,   idx) {
            idx = index("0123456789abcdef", tolower(ch))
            return idx - 1
        }
        function encode_utf8(cp,   b1, b2, b3, b4) {
            if (cp <= 0) { fail_json(); return "" }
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
            if (cp <= 1114111) {
                b1 = 240 + int(cp / 262144)
                b2 = 128 + (int(cp / 4096) % 64)
                b3 = 128 + (int(cp / 64) % 64)
                b4 = 128 + (cp % 64)
                return sprintf("%c%c%c%c", b1, b2, b3, b4)
            }
            fail_json()
            return ""
        }
        function parse_string(   out, c, esc, h1, h2, h3, h4, code, l1, l2, l3, l4, lo, full_cp) {
            if (substr(src, pos, 1) != "\"") { fail_json(); return "" }
            pos++
            out = ""
            while (pos <= slen) {
                c = substr(src, pos, 1)
                pos++
                if (c == "\"") {
                    last_str = out
                    return 1
                }
                if (c == "\\") {
                    if (pos > slen) { fail_json(); return 0 }
                    esc = substr(src, pos, 1)
                    pos++
                    if (esc == "\"") out = out "\""
                    else if (esc == "\\") out = out "\\"
                    else if (esc == "/") out = out "/"
                    else if (esc == "b") out = out "\b"
                    else if (esc == "f") out = out "\f"
                    else if (esc == "n") out = out "\n"
                    else if (esc == "r") out = out "\r"
                    else if (esc == "t") out = out "\t"
                    else if (esc == "u") {
                        if (pos + 3 > slen) { fail_json(); return 0 }
                        h1 = hex_val(substr(src, pos, 1))
                        h2 = hex_val(substr(src, pos + 1, 1))
                        h3 = hex_val(substr(src, pos + 2, 1))
                        h4 = hex_val(substr(src, pos + 3, 1))
                        if (h1 < 0 || h2 < 0 || h3 < 0 || h4 < 0) { fail_json(); return 0 }
                        pos += 4
                        code = ((h1 * 16 + h2) * 16 + h3) * 16 + h4
                        if (code >= 55296 && code <= 56319) {
                            if (pos + 5 > slen || substr(src, pos, 2) != "\\u") { fail_json(); return 0 }
                            pos += 2
                            l1 = hex_val(substr(src, pos, 1))
                            l2 = hex_val(substr(src, pos + 1, 1))
                            l3 = hex_val(substr(src, pos + 2, 1))
                            l4 = hex_val(substr(src, pos + 3, 1))
                            if (l1 < 0 || l2 < 0 || l3 < 0 || l4 < 0) { fail_json(); return 0 }
                            pos += 4
                            lo = ((l1 * 16 + l2) * 16 + l3) * 16 + l4
                            if (lo < 56320 || lo > 57343) { fail_json(); return 0 }
                            full_cp = 65536 + (code - 55296) * 1024 + (lo - 56320)
                            out = out encode_utf8(full_cp)
                        } else if (code >= 56320 && code <= 57343) {
                            fail_json(); return 0
                        } else {
                            out = out encode_utf8(code)
                            if (parse_err) return 0
                        }
                    } else {
                        fail_json(); return 0
                    }
                } else {
                    if (c in ctrl) { fail_json(); return 0 }
                    out = out c
                }
            }
            fail_json()
            return 0
        }
        function parse_number(   c, saw_digit) {
            if (substr(src, pos, 1) == "-") pos++
            if (pos > slen) { fail_json(); return 0 }
            c = substr(src, pos, 1)
            if (c == "0") {
                pos++
                if (pos <= slen) {
                    c = substr(src, pos, 1)
                    if (c >= "0" && c <= "9") { fail_json(); return 0 }
                }
            } else if (c >= "1" && c <= "9") {
                pos++
                while (pos <= slen) {
                    c = substr(src, pos, 1)
                    if (c >= "0" && c <= "9") pos++
                    else break
                }
            } else {
                fail_json(); return 0
            }
            if (substr(src, pos, 1) == ".") {
                pos++
                saw_digit = 0
                while (pos <= slen) {
                    c = substr(src, pos, 1)
                    if (c >= "0" && c <= "9") { saw_digit = 1; pos++ }
                    else break
                }
                if (!saw_digit) { fail_json(); return 0 }
            }
            c = substr(src, pos, 1)
            if (c == "e" || c == "E") {
                pos++
                c = substr(src, pos, 1)
                if (c == "+" || c == "-") pos++
                saw_digit = 0
                while (pos <= slen) {
                    c = substr(src, pos, 1)
                    if (c >= "0" && c <= "9") { saw_digit = 1; pos++ }
                    else break
                }
                if (!saw_digit) { fail_json(); return 0 }
            }
            return 1
        }
        function parse_array(path,   c, idx) {
            pos++
            skip_ws()
            if (substr(src, pos, 1) == "]") { pos++; return 1 }
            idx = 0
            while (pos <= slen) {
                if (!parse_value(path "[" idx "]")) return 0
                idx++
                skip_ws()
                c = substr(src, pos, 1)
                if (c == "]") { pos++; return 1 }
                if (c != ",") { fail_json(); return 0 }
                pos++
                skip_ws()
            }
            fail_json()
            return 0
        }
        function parse_object(path,   c, k, child_path) {
            obj_seen[path] = 1
            pos++
            skip_ws()
            if (substr(src, pos, 1) == "}") { pos++; return 1 }
            while (pos <= slen) {
                if (!parse_string()) return 0
                k = last_str
                skip_ws()
                if (substr(src, pos, 1) != ":") { fail_json(); return 0 }
                pos++
                skip_ws()
                child_path = (path == "" ? k : path SUBSEP k)
                if (!parse_value(child_path)) return 0
                skip_ws()
                c = substr(src, pos, 1)
                if (c == "}") { pos++; return 1 }
                if (c != ",") { fail_json(); return 0 }
                pos++
                skip_ws()
            }
            fail_json()
            return 0
        }
        function parse_value(path,   c) {
            skip_ws()
            if (pos > slen) { fail_json(); return 0 }
            c = substr(src, pos, 1)
            if (c == "{") return parse_object(path)
            if (c == "[") return parse_array(path)
            if (c == "\"") {
                if (!parse_string()) return 0
                str_seen[path] = 1
                str_val[path] = last_str
                return 1
            }
            if (c == "-" || (c >= "0" && c <= "9")) return parse_number()
            if (substr(src, pos, 4) == "true") { pos += 4; return 1 }
            if (substr(src, pos, 5) == "false") { pos += 5; return 1 }
            if (substr(src, pos, 4) == "null") { pos += 4; return 1 }
            fail_json()
            return 0
        }
        {
            src = src $0 "\n"
        }
        END {
            pos = 1
            slen = length(src)
            parse_err = 0
            if (!parse_value("") || parse_err) exit 1
            skip_ws()
            if (pos <= slen) exit 1
            if (!(("" in obj_seen) && ("platforms" in obj_seen))) exit 1

            if (mode == "validate") {
                exit 0
            } else if (mode == "top") {
                if (arg1 in str_seen) {
                    printf "%s", str_val[arg1]
                    exit 0
                }
                exit 2
            } else if (mode == "has-platform") {
                p = "platforms" SUBSEP arg1
                if (p in obj_seen) exit 0
                exit 2
            } else if (mode == "platform") {
                p = "platforms" SUBSEP arg1 SUBSEP arg2
                if (p in str_seen) {
                    printf "%s", str_val[p]
                    exit 0
                }
                exit 2
            }
            exit 1
        }
    ' "$_lq_file"
}

checksums_get_sha256() {
    _cg_cs="$1"
    _cg_fname="$2"
    awk -v target="$_cg_fname" '
        /^[[:space:]]*$/ || /^[[:space:]]*#/ { next }
        {
            raw = $0
            sub(/^[[:space:]]+/, "", raw)
            sub(/[[:space:]]+$/, "", raw)
            sp = match(raw, /[[:space:]]+/)
            if (sp == 0) {
                malformed = 1
                exit 1
            }
            digest = tolower(substr(raw, 1, sp - 1))
            fname = substr(raw, sp + RLENGTH)
            sub(/^\*/, "", fname)
            if (fname == "" || length(digest) != 64 || digest !~ /^[0-9a-f]+$/) {
                malformed = 1
                exit 1
            }
            if (fname == target) {
                matched = digest
                found = 1
            }
        }
        END {
            if (malformed) exit 1
            if (!found) exit 2
            printf "%s", matched
            exit 0
        }
    ' "$_cg_cs"
}

read_pinned_version() {
    _rpv_lf="${1:-$DEFAULT_LOCKFILE}"
    if [ -f "$DEFAULT_VERSION_FILE" ]; then
        _rpv_v=$(tr -d ' \t\r\n' < "$DEFAULT_VERSION_FILE")
        if [ -n "$_rpv_v" ]; then
            printf '%s' "$_rpv_v"
            return 0
        fi
    fi
    if [ -f "$_rpv_lf" ]; then
        _rpv_v=$(lockfile_query "$_rpv_lf" "top" "version" 2>/dev/null || true)
        if [ -n "$_rpv_v" ]; then
            printf '%s' "$_rpv_v"
            return 0
        fi
    fi
    printf '0.0.23'
}

version_output_matches() {
    _vom_out="$1"
    _vom_exp="$2"
    printf '%s' "$_vom_out" | awk -v expv="$_vom_exp" '
        BEGIN { ok = 0; elen = length(expv) }
        {
            s = $0
            slen = length(s)
            start = 1
            while (start <= slen) {
                idx = index(substr(s, start), expv)
                if (idx == 0) break
                pos = start + idx - 1
                prev = (pos > 1) ? substr(s, pos - 1, 1) : ""
                prev2 = (pos > 2) ? substr(s, pos - 2, 1) : ""
                nxt = (pos + elen <= slen) ? substr(s, pos + elen, 1) : ""
                left_ok = (prev == "" || prev !~ /[0-9A-Za-z._-]/) || (prev == "v" && (prev2 == "" || prev2 !~ /[0-9A-Za-z._-]/))
                right_ok = (nxt == "" || nxt !~ /[0-9A-Za-z._-]/)
                if (left_ok && right_ok) {
                    ok = 1
                    exit 0
                }
                start = pos + 1
            }
        }
        END { exit (ok ? 0 : 1) }
    '
}

resolve_isolated_db() {
    _rid_slot="$1"
    _rid_base="${2:-}"
    if [ -z "$_rid_slot" ] || [ "$_rid_slot" = "." ] || [ "$_rid_slot" = ".." ]; then
        printf 'Unsafe worker_slot: %s\n' "$_rid_slot" >&2
        return 1
    fi
    # Reject control characters, newlines, trailing dot, path separators, traversal, or unsafe chars
    if printf '%s' "$_rid_slot" | awk '
        BEGIN { bad = 0; nlines = 0 }
        {
            nlines++
            if (nlines > 1) { bad = 1; exit 1 }
            if ($0 !~ /^[A-Za-z0-9._-]+$/) { bad = 1; exit 1 }
            if ($0 ~ /\.\./ || substr($0, length($0), 1) == ".") { bad = 1; exit 1 }
            stem = $0
            sub(/\..*$/, "", stem)
            up = toupper(stem)
            if (up == "CON" || up == "PRN" || up == "AUX" || up == "NUL" || up ~ /^COM[1-9]$/ || up ~ /^LPT[1-9]$/) {
                bad = 1
                exit 1
            }
        }
        END { if (nlines != 1 || bad) exit 1; exit 0 }
    '; then
        :
    else
        printf 'Unsafe worker_slot: %s\n' "$_rid_slot" >&2
        return 1
    fi

    # Reject trailing newline in slot (awk treats trailing \n as end of line 1)
    _rid_clean=$(printf '%s' "$_rid_slot" | tr -d '\r\n')
    if [ "$_rid_clean" != "$_rid_slot" ]; then
        printf 'Unsafe worker_slot (newline): %s\n' "$_rid_slot" >&2
        return 1
    fi

    # Reject uppercase worker_slot on case-insensitive OSes (Windows / macOS) to prevent silent collisions
    _rid_os=$(uname -s 2>/dev/null | tr '[:upper:]' '[:lower:]')
    case "$_rid_os" in
        mingw*|msys*|cygwin*|darwin*)
            case "$_rid_slot" in
                *[A-Z]*)
                    printf 'Unsafe worker_slot (uppercase letters collide on case-insensitive filesystems; use lowercase): %s\n' "$_rid_slot" >&2
                    return 1
                    ;;
            esac
            ;;
    esac

    if [ -z "$_rid_base" ]; then
        _rid_tmp="${TMPDIR:-/tmp}"
        _rid_base="${_rid_tmp%/}/blood-db"
    fi

    if [ -L "$_rid_base" ]; then
        printf 'DB root must not be a symlink: %s\n' "$_rid_base" >&2
        return 1
    fi

    _rid_root=$(canonicalize_path "$_rid_base") || {
        printf 'Failed to canonicalize DB root: %s\n' "$_rid_base" >&2
        return 1
    }

    if [ -d "$_rid_root" ]; then
        if ! ls -A "$_rid_root" 2>/dev/null | awk -v slot="$_rid_slot" '
            BEGIN { low_slot = tolower(slot); bad = 0 }
            {
                if (tolower($0) == low_slot && $0 != slot) { bad = 1; exit 1 }
            }
            END { exit (bad ? 1 : 0) }
        '; then
            printf 'worker_slot case collision with existing entry in base_dir: %s\n' "$_rid_slot" >&2
            return 1
        fi
    fi

    _rid_cand="${_rid_root%/}/$_rid_slot"

    if [ -L "$_rid_cand" ]; then
        printf 'worker_slot escapes base_dir via symlink: %s\n' "$_rid_cand" >&2
        return 1
    fi
    if [ -d "$_rid_cand" ]; then
        _rid_cand_canon=$(CDPATH= cd -- "$_rid_cand" && pwd -P) || {
            printf 'Failed to canonicalize worker DB path: %s\n' "$_rid_cand" >&2
            return 1
        }
        if [ "$(dirname -- "$_rid_cand_canon")" != "${_rid_root%/}" ] || [ "$(basename -- "$_rid_cand_canon")" != "$_rid_slot" ]; then
            printf 'worker_slot escapes base_dir: %s\n' "$_rid_slot" >&2
            return 1
        fi
        _rid_cand="$_rid_cand_canon"
    fi

    printf '%s' "$_rid_cand"
}

verify_archive_cmd() {
    _va_archive="$1"
    _va_plat_in="$2"
    _va_lockfile="$3"
    _va_checksums="$4"
    _va_as_json="$5"

    if [ -n "$_va_plat_in" ]; then
        _va_plat=$(validate_platform "$_va_plat_in") || {
            emit_simple "verify-archive" "false" "Unsupported or unpinned platform: $_va_plat_in" "$_va_as_json"
            return 1
        }
    else
        _va_plat=$(detect_platform) || {
            emit_simple "verify-archive" "false" "Unsupported host platform" "$_va_as_json"
            return 1
        }
    fi

    if [ ! -f "$_va_archive" ]; then
        emit_simple "verify-archive" "false" "Archive file not found: $_va_archive" "$_va_as_json"
        return 1
    fi
    if [ ! -f "$_va_lockfile" ]; then
        emit_simple "verify-archive" "false" "Lockfile not found: $_va_lockfile" "$_va_as_json"
        return 1
    fi
    if [ ! -f "$_va_checksums" ]; then
        emit_simple "verify-archive" "false" "Checksums file not found: $_va_checksums" "$_va_as_json"
        return 1
    fi

    if ! lockfile_query "$_va_lockfile" "validate" >/dev/null 2>&1; then
        emit_simple "verify-archive" "false" "Invalid lockfile JSON structure: $_va_lockfile" "$_va_as_json"
        return 1
    fi
    if ! lockfile_query "$_va_lockfile" "has-platform" "$_va_plat" >/dev/null 2>&1; then
        emit_simple "verify-archive" "false" "Platform '$_va_plat' not found in lockfile" "$_va_as_json"
        return 1
    fi

    _va_expected_name=$(lockfile_query "$_va_lockfile" "platform" "$_va_plat" "archive" 2>/dev/null || true)
    _va_lock_sha=$(lockfile_query "$_va_lockfile" "platform" "$_va_plat" "sha256" 2>/dev/null | tr '[:upper:]' '[:lower:]' || true)
    if [ -z "$_va_expected_name" ] || ! is_valid_sha256 "$_va_lock_sha"; then
        emit_simple "verify-archive" "false" "Lockfile entry for '$_va_plat' is missing valid archive/sha256" "$_va_as_json"
        return 1
    fi

    _va_sums_sha=$(checksums_get_sha256 "$_va_checksums" "$_va_expected_name") || {
        emit_simple "verify-archive" "false" "Archive '$_va_expected_name' not found or malformed in checksums file" "$_va_as_json"
        return 1
    }

    if [ "$_va_lock_sha" != "$_va_sums_sha" ]; then
        emit_simple "verify-archive" "false" "Lockfile SHA-256 ($_va_lock_sha) disagrees with SHA256SUMS.txt ($_va_sums_sha) for $_va_expected_name" "$_va_as_json"
        return 1
    fi

    _va_actual_sha=$(compute_sha256 "$_va_archive") || {
        emit_simple "verify-archive" "false" "Failed to compute SHA-256 for $_va_archive" "$_va_as_json"
        return 1
    }

    if [ "$_va_actual_sha" != "$_va_lock_sha" ]; then
        _va_aname=$(basename -- "$_va_archive")
        emit_simple "verify-archive" "false" "SHA-256 mismatch for $_va_aname: expected $_va_lock_sha, got $_va_actual_sha" "$_va_as_json"
        return 1
    fi

    _va_aname=$(basename -- "$_va_archive")
    _va_extra=$(printf ',\n  "platform": "%s",\n  "expected_archive_name": "%s",\n  "lockfile_sha256": "%s",\n  "checksums_sha256": "%s",\n  "actual_sha256": "%s"' \
        "$(json_escape "$_va_plat")" "$(json_escape "$_va_expected_name")" "$_va_lock_sha" "$_va_sums_sha" "$_va_actual_sha")
    emit_simple "verify-archive" "true" "Verified $_va_aname ($_va_actual_sha)" "$_va_as_json" "$_va_extra"
    return 0
}

validate_member_path() {
    _vm_m="$1"
    if [ -z "$_vm_m" ]; then
        printf 'Unsafe empty archive member name\n' >&2
        return 1
    fi
    case "$_vm_m" in
        /*|~*|*\\*)
            printf 'Path traversal rejected (absolute/backslash): %s\n' "$_vm_m" >&2
            return 1
            ;;
        [A-Za-z]:*)
            printf 'Path traversal rejected (drive letter): %s\n' "$_vm_m" >&2
            return 1
            ;;
        ..|../*|*/..|*/../*)
            printf 'Path traversal rejected (.. segment): %s\n' "$_vm_m" >&2
            return 1
            ;;
    esac
    return 0
}

validate_member_list_file() {
    _vml_file="$1"
    _vml_expected_count="$2"
    (
        set -f
        _vml_seen=0
        while IFS= read -r _vml_entry || [ -n "$_vml_entry" ]; do
            _vml_entry=$(printf '%s' "$_vml_entry" | tr -d '\r')
            if [ -z "$_vml_entry" ]; then
                printf 'Unsafe empty/ambiguous archive member name\n' >&2
                exit 1
            fi
            if ! validate_member_path "$_vml_entry"; then
                exit 1
            fi
            _vml_seen=$((_vml_seen + 1))
        done < "$_vml_file"
        if [ "$_vml_seen" -le 0 ] || [ "$_vml_seen" -ne "$_vml_expected_count" ]; then
            printf 'Archive member list count mismatch (listed=%s, verified=%s)\n' "$_vml_seen" "$_vml_expected_count" >&2
            exit 1
        fi
        exit 0
    )
}

extract_tar_safely() {
    _et_archive="$1"
    _et_stage="$2"
    _et_fmt_hint="${3:-$_et_archive}"
    _et_fmt_low=$(printf '%s' "$_et_fmt_hint" | tr '[:upper:]' '[:lower:]')
    case "$_et_fmt_low" in
        *.tar.gz|*.tgz) _et_list_v="-tzvf"; _et_list_n="-tzf"; _et_ext="-xzf" ;;
        *.tar)          _et_list_v="-tvf";  _et_list_n="-tf";  _et_ext="-xf" ;;
        *) printf 'Unsupported tar format: %s\n' "$_et_fmt_hint" >&2; return 1 ;;
    esac

    _et_vlist=$(mktemp "${TMPDIR:-/tmp}/blood-tar-v-XXXXXX") || return 1
    _et_nlist=$(mktemp "${TMPDIR:-/tmp}/blood-tar-n-XXXXXX") || { rm -f "$_et_vlist"; return 1; }

    if ! tar "$_et_list_v" "$_et_archive" > "$_et_vlist" 2>/dev/null; then
        rm -f "$_et_vlist" "$_et_nlist"
        printf 'Failed to inspect tar archive entries: %s\n' "$_et_archive" >&2
        return 1
    fi

    _et_vcount=$(awk '
        /^[[:space:]]*$/ { next }
        {
            c = substr($0, 1, 1)
            if (c != "-" && c != "d") {
                print "Rejected symlink/hardlink/special tar entry: " $0 > "/dev/stderr"
                bad = 1
                exit 1
            }
            cnt++
        }
        END {
            if (bad || cnt == 0) exit 1
            printf "%d", cnt
        }
    ' "$_et_vlist") || {
        rm -f "$_et_vlist" "$_et_nlist"
        return 1
    }

    if ! tar "$_et_list_n" "$_et_archive" > "$_et_nlist" 2>/dev/null; then
        rm -f "$_et_vlist" "$_et_nlist"
        printf 'Failed to list tar archive member paths: %s\n' "$_et_archive" >&2
        return 1
    fi

    if ! validate_member_list_file "$_et_nlist" "$_et_vcount"; then
        rm -f "$_et_vlist" "$_et_nlist"
        return 1
    fi
    rm -f "$_et_vlist" "$_et_nlist"

    if ! tar "$_et_ext" "$_et_archive" -C "$_et_stage"; then
        printf 'Failed to extract tar archive: %s\n' "$_et_archive" >&2
        return 1
    fi

    _et_links=$(find "$_et_stage" -type l) || return 1
    if [ -n "$_et_links" ]; then
        printf 'Rejected symlink materialized during tar extraction\n' >&2
        return 1
    fi
    return 0
}

extract_zip_safely() {
    _ez_archive="$1"
    _ez_stage="$2"
    if ! command -v unzip >/dev/null 2>&1; then
        printf 'unzip tool not found for extracting %s\n' "$_ez_archive" >&2
        return 1
    fi

    _ez_vlist=$(mktemp "${TMPDIR:-/tmp}/blood-zip-v-XXXXXX") || return 1
    _ez_nlist=$(mktemp "${TMPDIR:-/tmp}/blood-zip-n-XXXXXX") || { rm -f "$_ez_vlist"; return 1; }

    _ez_inspected="0"
    if command -v zipinfo >/dev/null 2>&1; then
        if zipinfo -l "$_ez_archive" > "$_ez_vlist" 2>/dev/null; then
            _ez_inspected="1"
        fi
    fi
    if [ "$_ez_inspected" != "1" ]; then
        if unzip -Z -l "$_ez_archive" > "$_ez_vlist" 2>/dev/null; then
            _ez_inspected="1"
        fi
    fi
    if [ "$_ez_inspected" != "1" ]; then
        rm -f "$_ez_vlist" "$_ez_nlist"
        printf 'Failed to inspect ZIP metadata (zipinfo -l / unzip -Z -l required)\n' >&2
        return 1
    fi

    # Fail closed: allowlist ONLY regular files (-) and directories (d) in column 1
    _ez_vcount=$(awk '
        /^Archive:/ || /^Zip file size:/ || /^[0-9]+ files?,/ || /^Empty zipfile/ || /^[[:space:]]*$/ { next }
        {
            c = substr($1, 1, 1)
            if (c != "-" && c != "d") {
                print "Rejected special/symlink zip entry: " $0 > "/dev/stderr"
                bad = 1
                exit 1
            }
            cnt++
        }
        END {
            if (bad || cnt == 0) exit 1
            printf "%d", cnt
        }
    ' "$_ez_vlist") || {
        rm -f "$_ez_vlist" "$_ez_nlist"
        return 1
    }

    _ez_listed="0"
    if command -v zipinfo >/dev/null 2>&1 && zipinfo -1 "$_ez_archive" > "$_ez_nlist" 2>/dev/null; then
        _ez_listed="1"
    elif unzip -Z -1 "$_ez_archive" > "$_ez_nlist" 2>/dev/null; then
        _ez_listed="1"
    fi
    if [ "$_ez_listed" != "1" ]; then
        rm -f "$_ez_vlist" "$_ez_nlist"
        printf 'Failed to list ZIP member paths: %s\n' "$_ez_archive" >&2
        return 1
    fi

    if ! validate_member_list_file "$_ez_nlist" "$_ez_vcount"; then
        rm -f "$_ez_vlist" "$_ez_nlist"
        return 1
    fi
    rm -f "$_ez_vlist" "$_ez_nlist"

    if ! unzip -q "$_ez_archive" -d "$_ez_stage"; then
        printf 'Failed to extract ZIP archive: %s\n' "$_ez_archive" >&2
        return 1
    fi

    _ez_links=$(find "$_ez_stage" -type l) || return 1
    if [ -n "$_ez_links" ]; then
        printf 'Rejected symlink materialized during ZIP extraction\n' >&2
        return 1
    fi
    return 0
}

wget_https_only_download() {
    _wh_url="$1"
    _wh_dest="$2"
    _wh_cur="$_wh_url"
    _wh_hops=0
    _wh_max=5
    _wh_hdr=$(mktemp "${TMPDIR:-/tmp}/blood-wget-hdr-XXXXXX") || return 1

    while :; do
        case "$_wh_cur" in
            https://*) ;;
            *)
                rm -f "$_wh_hdr" "$_wh_dest"
                printf 'Refusing non-HTTPS redirect target: %s\n' "$_wh_cur" >&2
                return 2
                ;;
        esac

        _wh_rc=0
        wget --server-response --max-redirect=0 --https-only -U "fractalpus-blood-bootstrap/1.0" -O "$_wh_dest" "$_wh_cur" 2>"$_wh_hdr" || _wh_rc=$?
        if [ "$_wh_rc" -eq 0 ]; then
            rm -f "$_wh_hdr"
            return 0
        fi
        rm -f "$_wh_dest"

        _wh_code=$(awk '/^[[:space:]]*HTTP\/[0-9.]+[[:space:]]+[0-9]+/ { code = $2 } END { print code }' "$_wh_hdr")
        case "$_wh_code" in
            301|302|303|307|308)
                _wh_hops=$((_wh_hops + 1))
                if [ "$_wh_hops" -gt "$_wh_max" ]; then
                    rm -f "$_wh_hdr"
                    printf 'Too many HTTPS redirects (>%s) for %s\n' "$_wh_max" "$_wh_url" >&2
                    return 1
                fi
                _wh_loc=$(awk '
                    tolower($0) ~ /^[[:space:]]*location:[[:space:]]*/ {
                        val = $0
                        sub(/^[[:space:]]*[Ll][Oo][Cc][Aa][Tt][Ii][Oo][Nn]:[[:space:]]*/, "", val)
                        sub(/\r$/, "", val)
                        sub(/[[:space:]]+$/, "", val)
                        loc = val
                    }
                    END { print loc }
                ' "$_wh_hdr")
                if [ -z "$_wh_loc" ]; then
                    rm -f "$_wh_hdr"
                    return 1
                fi
                case "$_wh_loc" in
                    https://*) _wh_cur="$_wh_loc" ;;
                    /*)
                        _wh_origin=$(printf '%s' "$_wh_cur" | awk '{ match($0, /^https:\/\/[^\/]+/); print substr($0, RSTART, RLENGTH) }')
                        _wh_cur="${_wh_origin}${_wh_loc}"
                        ;;
                    *)
                        rm -f "$_wh_hdr"
                        printf 'Refusing non-HTTPS redirect target: %s\n' "$_wh_loc" >&2
                        return 2
                        ;;
                esac
                ;;
            *)
                rm -f "$_wh_hdr"
                return "$_wh_rc"
                ;;
        esac
    done
}

download_https_archive() {
    _dl_url="$1"
    _dl_dest="$2"
    _dl_repo="$3"
    _dl_tag="$4"
    _dl_aname="$5"

    case "$_dl_url" in
        https://*) ;;
        *)
            printf 'Refusing non-HTTPS download URL: %s\n' "$_dl_url" >&2
            return 2
            ;;
    esac

    if command -v curl >/dev/null 2>&1; then
        _dl_rc=0
        curl --proto '=https' --proto-redir '=https' --tlsv1.2 --max-redirs 5 -fsSL -A "fractalpus-blood-bootstrap/1.0" -o "$_dl_dest" "$_dl_url" || _dl_rc=$?
        if [ "$_dl_rc" -eq 0 ]; then
            return 0
        fi
        rm -f "$_dl_dest"
        # Exit 1 from curl is CURLE_UNSUPPORTED_PROTOCOL (e.g. blocked http:// redirect)
        if [ "$_dl_rc" -eq 1 ]; then
            printf 'Refusing non-HTTPS redirect during download of %s\n' "$_dl_url" >&2
            return 2
        fi
    elif command -v wget >/dev/null 2>&1; then
        _dl_rc=0
        wget_https_only_download "$_dl_url" "$_dl_dest" || _dl_rc=$?
        if [ "$_dl_rc" -eq 0 ]; then
            return 0
        fi
        rm -f "$_dl_dest"
        if [ "$_dl_rc" -eq 2 ]; then
            return 2
        fi
    fi

    if command -v gh >/dev/null 2>&1 && [ -n "$_dl_repo" ] && [ -n "$_dl_tag" ] && [ -n "$_dl_aname" ]; then
        _dl_gh_tmp=$(mktemp -d "$(dirname -- "$_dl_dest")/.blood-gh-XXXXXX") || return 1
        if gh release download "$_dl_tag" --repo "$_dl_repo" --pattern "$_dl_aname" --dir "$_dl_gh_tmp" --clobber >/dev/null 2>&1 && [ -f "$_dl_gh_tmp/$_dl_aname" ]; then
            if mv -f "$_dl_gh_tmp/$_dl_aname" "$_dl_dest"; then
                rm -rf "$_dl_gh_tmp"
                return 0
            fi
        fi
        rm -rf "$_dl_gh_tmp"
        rm -f "$_dl_dest"
    fi

    printf 'HTTPS download failed for %s\n' "$_dl_url" >&2
    return 1
}

validate_layout_readonly() {
    _vlr_root="$1"
    _vlr_bin_rel="$2"
    _vlr_std_rel="$3"

    if [ ! -f "$_vlr_root/$_vlr_bin_rel" ] || [ -L "$_vlr_root/$_vlr_bin_rel" ]; then
        printf 'Expected Blood binary not found (or is symlink): %s\n' "$_vlr_root/$_vlr_bin_rel" >&2
        return 1
    fi

    if [ ! -d "$_vlr_root/$_vlr_std_rel" ]; then
        printf 'Expected std-store directory not found: %s\n' "$_vlr_root/$_vlr_std_rel" >&2
        return 1
    fi

    if [ ! -f "$_vlr_root/$_vlr_std_rel/sysroot.k2" ]; then
        if [ ! -d "$_vlr_root/$_vlr_std_rel/k2-std" ] || [ -z "$(ls -A "$_vlr_root/$_vlr_std_rel/k2-std" 2>/dev/null)" ]; then
            printf 'std-store at %s is empty or missing sysroot.k2 / k2-std/\n' "$_vlr_std_rel" >&2
            return 1
        fi
    fi
    return 0
}

validate_extracted_layout() {
    _vl_stage="$1"
    _vl_bin_rel="$2"
    _vl_std_rel="$3"

    if [ ! -f "$_vl_stage/$_vl_bin_rel" ]; then
        _vl_count=0
        _vl_only=""
        for _vl_child in "$_vl_stage"/* "$_vl_stage"/.[!.]* "$_vl_stage"/..?*; do
            [ -e "$_vl_child" ] || [ -L "$_vl_child" ] || continue
            _vl_count=$((_vl_count + 1))
            _vl_only="$_vl_child"
        done
        if [ "$_vl_count" -eq 1 ] && [ -d "$_vl_only" ] && [ -f "$_vl_only/$_vl_bin_rel" ] && [ -d "$_vl_only/$_vl_std_rel" ]; then
            for _vl_item in "$_vl_only"/* "$_vl_only"/.[!.]* "$_vl_only"/..?*; do
                [ -e "$_vl_item" ] || [ -L "$_vl_item" ] || continue
                if ! mv "$_vl_item" "$_vl_stage/"; then
                    printf 'Failed to flatten archive wrapper item: %s\n' "$_vl_item" >&2
                    return 1
                fi
            done
            if ! rmdir "$_vl_only"; then
                printf 'Failed to remove empty archive wrapper dir: %s\n' "$_vl_only" >&2
                return 1
            fi
        fi
    fi

    if ! validate_layout_readonly "$_vl_stage" "$_vl_bin_rel" "$_vl_std_rel"; then
        return 1
    fi

    if ! chmod +x "$_vl_stage/$_vl_bin_rel"; then
        printf 'Failed to set executable bit on %s\n' "$_vl_stage/$_vl_bin_rel" >&2
        return 1
    fi
    return 0
}

install_cmd() {
    _ic_dest="$1"
    _ic_plat_in="$2"
    _ic_archive="$3"
    _ic_lockfile="$4"
    _ic_checksums="$5"
    _ic_cache_dir="$6"
    _ic_verify_only="$7"
    _ic_skip_ver="$8"
    _ic_as_json="$9"

    if [ -n "$_ic_plat_in" ]; then
        _ic_plat=$(validate_platform "$_ic_plat_in") || {
            emit_simple "install" "false" "Unsupported or unpinned platform: $_ic_plat_in" "$_ic_as_json"
            return 1
        }
    else
        _ic_plat=$(detect_platform) || {
            emit_simple "install" "false" "Unsupported host platform" "$_ic_as_json"
            return 1
        }
    fi

    if [ ! -f "$_ic_lockfile" ]; then
        emit_simple "install" "false" "Lockfile not found: $_ic_lockfile" "$_ic_as_json"
        return 1
    fi
    if ! lockfile_query "$_ic_lockfile" "validate" >/dev/null 2>&1; then
        emit_simple "install" "false" "Invalid lockfile JSON structure: $_ic_lockfile" "$_ic_as_json"
        return 1
    fi
    if ! lockfile_query "$_ic_lockfile" "has-platform" "$_ic_plat" >/dev/null 2>&1; then
        emit_simple "install" "false" "Platform '$_ic_plat' not found in lockfile" "$_ic_as_json"
        return 1
    fi

    _ic_aname=$(lockfile_query "$_ic_lockfile" "platform" "$_ic_plat" "archive" 2>/dev/null || true)
    _ic_bin_rel=$(lockfile_query "$_ic_lockfile" "platform" "$_ic_plat" "binary_relpath" 2>/dev/null || true)
    _ic_std_rel=$(lockfile_query "$_ic_lockfile" "platform" "$_ic_plat" "std_store_relpath" 2>/dev/null || true)
    _ic_url=$(lockfile_query "$_ic_lockfile" "platform" "$_ic_plat" "url" 2>/dev/null || true)
    _ic_repo=$(lockfile_query "$_ic_lockfile" "top" "repo" 2>/dev/null || true)
    _ic_tag=$(lockfile_query "$_ic_lockfile" "top" "tag" 2>/dev/null || true)
    _ic_pinned_ver=$(read_pinned_version "$_ic_lockfile")

    [ -n "$_ic_bin_rel" ] || _ic_bin_rel="blood"
    [ -n "$_ic_std_rel" ] || _ic_std_rel="std-store"
    if [ -z "$_ic_aname" ]; then
        emit_simple "install" "false" "Platform '$_ic_plat' is missing archive entry in lockfile" "$_ic_as_json"
        return 1
    fi

    if [ "$_ic_verify_only" = "1" ] && [ -z "$_ic_archive" ]; then
        if [ -z "$_ic_dest" ]; then
            emit_simple "install" "false" "--dest or --archive is required with --verify-only" "$_ic_as_json"
            return 1
        fi
        if ! validate_layout_readonly "$_ic_dest" "$_ic_bin_rel" "$_ic_std_rel" >/dev/null 2>&1; then
            emit_simple "install" "false" "Installed Blood layout validation failed at $_ic_dest" "$_ic_as_json"
            return 1
        fi
        if [ "$_ic_skip_ver" != "1" ]; then
            _ic_vout=$(run_with_timeout 15 "$_ic_dest/$_ic_bin_rel" --version 2>&1) || {
                emit_simple "install" "false" "Blood binary failed --version check" "$_ic_as_json"
                return 1
            }
            if ! version_output_matches "$_ic_vout" "$_ic_pinned_ver"; then
                emit_simple "install" "false" "Blood version mismatch: expected $_ic_pinned_ver, got $_ic_vout" "$_ic_as_json"
                return 1
            fi
        fi
        _ic_extra=$(printf ',\n  "platform": "%s",\n  "blood_bin": "%s",\n  "std_store": "%s",\n  "version": "%s"' \
            "$(json_escape "$_ic_plat")" "$(json_escape "$_ic_dest/$_ic_bin_rel")" "$(json_escape "$_ic_dest/$_ic_std_rel")" "$(json_escape "$_ic_pinned_ver")")
        emit_simple "install" "true" "Verified installed Blood ($_ic_plat) at $_ic_dest" "$_ic_as_json" "$_ic_extra"
        return 0
    fi

    _ic_tmp_dl=""
    _ic_part_file=""
    _ic_stage=""
    _ic_lock_dir=""
    _ic_backup=""
    _ic_dest_abs=""
    _ic_in_crit="0"
    _ic_pending_sig=""
    # The parent records signals. Each mutating utility inherits SIG_IGN
    # across exec so a group signal cannot obscure its completion status.
    _ic_guard() (
        trap '' INT TERM HUP
        exec "$@"
    )
    _ic_restore() {
        if [ -n "$_ic_backup" ] && [ -e "$_ic_backup" ] && [ ! -e "$_ic_dest_abs" ]; then
            _ic_guard mv "$_ic_backup" "$_ic_dest_abs" || return 1
            _ic_backup=""
        fi
    }
    _ic_release() {
        _ic_guard rmdir "$_ic_lock_dir" || return 1
        _ic_lock_dir=""
    }
    _ic_cleanup() {
        _ic_c_rc=$?
        _ic_in_crit="1"
        # Retry failed rollback/release only while we still own the lock.
        if [ -n "$_ic_lock_dir" ]; then
            if ! _ic_restore; then
                printf 'Failed to restore %s from %s\n' "$_ic_dest_abs" "$_ic_backup" >&2
                _ic_c_rc=1
            fi
            if ! _ic_release; then
                printf 'Failed to release install lock %s\n' "$_ic_lock_dir" >&2
                _ic_c_rc=1
            fi
        fi
        if [ -n "${_ic_part_file:-}" ] && [ -f "$_ic_part_file" ]; then rm -f "$_ic_part_file" || true; fi
        if [ -n "${_ic_stage:-}" ] && [ -d "$_ic_stage" ]; then rm -rf "$_ic_stage" || true; fi
        if [ -n "${_ic_tmp_dl:-}" ] && [ -d "$_ic_tmp_dl" ]; then rm -rf "$_ic_tmp_dl" || true; fi
        exit "${_ic_pending_sig:-$_ic_c_rc}"
    }
    _ic_on_int() {
        if [ "$_ic_in_crit" = "1" ]; then _ic_pending_sig="130"; return 0; fi
        exit 130
    }
    _ic_on_term() {
        if [ "$_ic_in_crit" = "1" ]; then _ic_pending_sig="143"; return 0; fi
        exit 143
    }
    _ic_on_hup() {
        if [ "$_ic_in_crit" = "1" ]; then _ic_pending_sig="129"; return 0; fi
        exit 129
    }
    trap _ic_cleanup EXIT
    trap _ic_on_int INT
    trap _ic_on_term TERM
    trap _ic_on_hup HUP

    _ic_tmp_dl=$(mktemp -d "${TMPDIR:-/tmp}/blood-dl-XXXXXX")
    _ic_snapshot="$_ic_tmp_dl/$_ic_aname"
    _ic_local_archive=""
    _ic_verified="0"

    if [ -n "$_ic_archive" ]; then
        if [ -f "$_ic_archive" ]; then
            _ic_exp_leaf=$(basename -- "$_ic_archive")
            _ic_snapshot="$_ic_tmp_dl/$_ic_exp_leaf"
            cp "$_ic_archive" "$_ic_snapshot"
            _ic_local_archive="$_ic_snapshot"
        else
            _ic_local_archive="$_ic_archive"
        fi
    else
        if [ -n "$_ic_cache_dir" ]; then
            mkdir -p "$_ic_cache_dir"
            _ic_cached="${_ic_cache_dir%/}/$_ic_aname"
            if [ -f "$_ic_cached" ]; then
                if cp "$_ic_cached" "$_ic_snapshot" 2>/dev/null && ( verify_archive_cmd "$_ic_snapshot" "$_ic_plat" "$_ic_lockfile" "$_ic_checksums" "0" ) >/dev/null 2>&1; then
                    _ic_local_archive="$_ic_snapshot"
                    _ic_verified="1"
                else
                    # Purge corrupt cache hit and private copy before re-downloading
                    rm -f "$_ic_snapshot" "$_ic_cached" || true
                fi
            fi
            if [ "$_ic_verified" != "1" ]; then
                if ! download_https_archive "$_ic_url" "$_ic_snapshot" "$_ic_repo" "$_ic_tag" "$_ic_aname"; then
                    rm -f "$_ic_snapshot" || true
                    emit_simple "install" "false" "Failed to download $_ic_url (HTTPS required)" "$_ic_as_json"
                    return 1
                fi
                if ! ( verify_archive_cmd "$_ic_snapshot" "$_ic_plat" "$_ic_lockfile" "$_ic_checksums" "0" ) >/dev/null 2>&1; then
                    rm -f "$_ic_snapshot" || true
                    emit_simple "install" "false" "SHA-256 verification failed for downloaded $_ic_aname" "$_ic_as_json"
                    return 1
                fi
                # Atomically publish a copy of the verified private snapshot into shared cache
                _ic_part_file=$(mktemp "${_ic_cache_dir%/}/.${_ic_aname}.part.XXXXXX")
                if ! cp "$_ic_snapshot" "$_ic_part_file" || ! mv -f "$_ic_part_file" "$_ic_cached"; then
                    rm -f "$_ic_part_file" || true
                    _ic_part_file=""
                    emit_simple "install" "false" "Failed to publish verified archive to cache $_ic_cached" "$_ic_as_json"
                    return 1
                fi
                _ic_part_file=""
                _ic_local_archive="$_ic_snapshot"
                _ic_verified="1"
            fi
        else
            if ! download_https_archive "$_ic_url" "$_ic_snapshot" "$_ic_repo" "$_ic_tag" "$_ic_aname"; then
                rm -f "$_ic_snapshot" || true
                emit_simple "install" "false" "Failed to download $_ic_url (HTTPS required)" "$_ic_as_json"
                return 1
            fi
            _ic_local_archive="$_ic_snapshot"
        fi
    fi

    if [ "$_ic_verified" != "1" ]; then
        if ! _ic_verify_msg=$(verify_archive_cmd "$_ic_local_archive" "$_ic_plat" "$_ic_lockfile" "$_ic_checksums" "0"); then
            emit_simple "install" "false" "${_ic_verify_msg#*verify-archive: }" "$_ic_as_json"
            return 1
        fi
    fi
    _ic_lock_sha=$(lockfile_query "$_ic_lockfile" "platform" "$_ic_plat" "sha256" 2>/dev/null | tr '[:upper:]' '[:lower:]' || true)
    _ic_sha=$(compute_sha256 "$_ic_local_archive") || {
        emit_simple "install" "false" "Failed to compute SHA-256 for verified snapshot" "$_ic_as_json"
        return 1
    }
    if [ -z "$_ic_lock_sha" ] || [ "$_ic_sha" != "$_ic_lock_sha" ]; then
        emit_simple "install" "false" "Verified snapshot SHA-256 mismatch: expected $_ic_lock_sha, got $_ic_sha" "$_ic_as_json"
        return 1
    fi

    if [ "$_ic_verify_only" = "1" ]; then
        _ic_extra=$(printf ',\n  "platform": "%s",\n  "sha256": "%s",\n  "version": "%s"' \
            "$(json_escape "$_ic_plat")" "$_ic_sha" "$(json_escape "$_ic_pinned_ver")")
        emit_simple "install" "true" "Verify-only passed for $_ic_aname ($_ic_sha)" "$_ic_as_json" "$_ic_extra"
        return 0
    fi

    if [ -z "$_ic_dest" ]; then
        emit_simple "install" "false" "--dest (or --install-dir) is required" "$_ic_as_json"
        return 1
    fi

    _ic_dest_parent=$(dirname -- "$_ic_dest")
    mkdir -p "$_ic_dest_parent"
    _ic_dest_parent_abs=$(CDPATH= cd -- "$_ic_dest_parent" && pwd -P)
    _ic_dest_leaf=$(basename -- "$_ic_dest")
    _ic_dest_abs="$_ic_dest_parent_abs/$_ic_dest_leaf"
    _ic_stage=$(mktemp -d "$_ic_dest_parent_abs/.blood-stage-XXXXXX")

    _ic_fmt_hint="$_ic_local_archive"
    if [ -z "$_ic_archive" ]; then
        _ic_fmt_hint="$_ic_aname"
    fi
    _ic_fmt_low=$(printf '%s' "$_ic_fmt_hint" | tr '[:upper:]' '[:lower:]')
    _ic_ext_err="$_ic_tmp_dl/extract.err"
    case "$_ic_fmt_low" in
        *.tar.gz|*.tgz|*.tar)
            if ! extract_tar_safely "$_ic_local_archive" "$_ic_stage" "$_ic_fmt_hint" 2>"$_ic_ext_err"; then
                _ic_err_msg=$(tr '\r\n' ' ' < "$_ic_ext_err" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')
                [ -n "$_ic_err_msg" ] || _ic_err_msg="Safe tar extraction failed (rejected unsafe entry)"
                emit_simple "install" "false" "$_ic_err_msg" "$_ic_as_json"
                return 1
            fi
            ;;
        *.zip)
            if ! extract_zip_safely "$_ic_local_archive" "$_ic_stage" 2>"$_ic_ext_err"; then
                _ic_err_msg=$(tr '\r\n' ' ' < "$_ic_ext_err" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')
                [ -n "$_ic_err_msg" ] || _ic_err_msg="Safe zip extraction failed (rejected unsafe entry)"
                emit_simple "install" "false" "$_ic_err_msg" "$_ic_as_json"
                return 1
            fi
            ;;
        *)
            emit_simple "install" "false" "Unsupported archive format: $_ic_fmt_hint" "$_ic_as_json"
            return 1
            ;;
    esac

    if ! validate_extracted_layout "$_ic_stage" "$_ic_bin_rel" "$_ic_std_rel"; then
        emit_simple "install" "false" "Extracted toolchain layout validation failed" "$_ic_as_json"
        return 1
    fi

    _ic_host_plat=$(detect_platform 2>/dev/null || true)
    if [ "$_ic_skip_ver" != "1" ] && [ "$_ic_host_plat" = "$_ic_plat" ]; then
        _ic_vout=$(run_with_timeout 15 "$_ic_stage/$_ic_bin_rel" --version 2>&1) || {
            emit_simple "install" "false" "Extracted Blood binary failed --version check" "$_ic_as_json"
            return 1
        }
        if ! version_output_matches "$_ic_vout" "$_ic_pinned_ver"; then
            emit_simple "install" "false" "Extracted Blood version mismatch: expected $_ic_pinned_ver, got $_ic_vout" "$_ic_as_json"
            return 1
        fi
    fi

    # Serialize atomic replacement with POSIX mkdir lock and deferred signal recording
    _ic_safe_leaf=$(printf '%s' "$_ic_dest_leaf" | LC_ALL=C tr -c 'A-Za-z0-9._-' '_')
    _ic_lock_target="$_ic_dest_parent_abs/.blood-install-${_ic_safe_leaf}.lock"
    _ic_waited=0
    while :; do
        _ic_in_crit="1"
        if _ic_guard mkdir "$_ic_lock_target" 2>/dev/null; then
            _ic_lock_dir="$_ic_lock_target"
            break
        fi
        _ic_in_crit="0"
        if [ -n "$_ic_pending_sig" ]; then
            exit "$_ic_pending_sig"
        fi
        _ic_waited=$((_ic_waited + 1))
        if [ "$_ic_waited" -ge 30 ]; then
            emit_simple "install" "false" "Timed out waiting for install lock on $_ic_dest_abs" "$_ic_as_json"
            return 1
        fi
        sleep 1
    done

    # Skip mutation on a signal during acquisition. Once started, finish
    # replacement or rollback under the lock before honoring any signal.
    _ic_error=""
    if [ -z "$_ic_pending_sig" ]; then
        if [ -e "$_ic_dest_abs" ]; then
            _ic_backup="${_ic_stage}.backup"
            if ! _ic_guard mv "$_ic_dest_abs" "$_ic_backup"; then
                _ic_error="Failed to back up existing destination $_ic_dest_abs"
            fi
        fi
        if [ -z "$_ic_error" ]; then
            if _ic_guard mv "$_ic_stage" "$_ic_dest_abs"; then
                _ic_stage=""
                if [ -n "$_ic_backup" ]; then
                    if _ic_guard rm -rf "$_ic_backup"; then
                        _ic_backup=""
                    else
                        _ic_error="Failed to remove backup $_ic_backup"
                    fi
                fi
            else
                _ic_error="Atomic swap into $_ic_dest_abs failed"
            fi
        fi
    fi
    if ! _ic_restore; then
        _ic_error="${_ic_error:+$_ic_error. }Failed to restore $_ic_dest_abs from $_ic_backup"
    elif ! _ic_release; then
        _ic_error="${_ic_error:+$_ic_error. }Failed to release install lock $_ic_lock_dir"
    fi
    if [ -n "$_ic_error" ]; then
        emit_simple "install" "false" "$_ic_error" "$_ic_as_json"
    fi
    _ic_in_crit="0"
    if [ -n "$_ic_pending_sig" ]; then
        exit "$_ic_pending_sig"
    fi
    if [ -n "$_ic_error" ]; then return 1; fi

    _ic_extra=$(printf ',\n  "platform": "%s",\n  "dest": "%s",\n  "blood_bin": "%s",\n  "std_store": "%s",\n  "version": "%s",\n  "sha256": "%s"' \
        "$(json_escape "$_ic_plat")" \
        "$(json_escape "$_ic_dest_abs")" \
        "$(json_escape "$_ic_dest_abs/$_ic_bin_rel")" \
        "$(json_escape "$_ic_dest_abs/$_ic_std_rel")" \
        "$(json_escape "$_ic_pinned_ver")" \
        "$_ic_sha")
    emit_simple "install" "true" "Installed Blood ($_ic_plat) into $_ic_dest_abs" "$_ic_as_json" "$_ic_extra"
    return 0
}

resolve_blood_bin() {
    _rb_in="${1:-${BLOOD_BIN:-}}"
    if [ -n "$_rb_in" ]; then
        case "$_rb_in" in
            */*|*\\*|.*) canonicalize_path "$_rb_in" || printf '%s' "$_rb_in" ;;
            *) command -v "$_rb_in" 2>/dev/null || printf '%s' "$_rb_in" ;;
        esac
        return 0
    fi
    command -v blood 2>/dev/null || true
}

preflight_cmd() {
    _pf_bin_in="$1"
    _pf_ws="$2"
    _pf_db_dir="$3"
    _pf_slot="$4"
    _pf_lockfile="$5"
    _pf_as_json="$6"

    _pf_all_ok="true"
    _pf_clang_status="fail"
    _pf_clang_detail="clang not found on PATH"
    _pf_clang_ver=""

    if command -v clang >/dev/null 2>&1; then
        _pf_clang_out=""
        _pf_clang_rc=0
        _pf_clang_out=$(run_with_timeout 15 clang --version 2>&1) || _pf_clang_rc=$?
        if [ "$_pf_clang_rc" -eq 0 ]; then
            _pf_clang_ver=$(printf '%s\n' "$_pf_clang_out" | awk '
                tolower($0) ~ /clang version[[:space:]]+[0-9]+\.[0-9]+/ {
                    line = $0
                    sub(/^.*[Cc][Ll][Aa][Nn][Gg][[:space:]]+[Vv][Ee][Rr][Ss][Ii][Oo][Nn][[:space:]]+/, "", line)
                    match(line, /^[0-9]+\.[0-9]+(\.[0-9]+)?/)
                    if (RLENGTH > 0) {
                        print substr(line, RSTART, RLENGTH)
                        exit 0
                    }
                }
            ')
            _pf_clang_major=$(printf '%s' "$_pf_clang_ver" | awk -F. '{print $1}')
            if [ -n "$_pf_clang_major" ] && [ "$_pf_clang_major" -ge 16 ] 2>/dev/null; then
                _pf_clang_status="ok"
                _pf_clang_detail="Clang $_pf_clang_ver >= 16"
            else
                _pf_clang_detail="Clang version unsupported or unparseable: $_pf_clang_ver"
            fi
        else
            _pf_clang_detail="clang --version exited with code $_pf_clang_rc"
        fi
    fi
    [ "$_pf_clang_status" = "ok" ] || _pf_all_ok="false"

    _pf_resolved=$(resolve_blood_bin "$_pf_bin_in")
    _pf_expected_ver=$(read_pinned_version "$_pf_lockfile")
    _pf_ver_status="fail"
    _pf_ver_out=""
    _pf_ver_rc=0
    _pf_chk_status="skipped"
    _pf_chk_rc=0
    _pf_chk_stdout=""
    _pf_chk_stderr=""
    _pf_chk_detail=""
    _pf_chk_stage=""
    _pf_check_cwd=""
    _pf_iso_db=""
    _pf_lock_cwd=""

    if [ -n "$_pf_resolved" ]; then
        _pf_ver_out=$(run_with_timeout 15 "$_pf_resolved" --version 2>&1) || _pf_ver_rc=$?
        if [ "$_pf_ver_rc" -eq 0 ] && version_output_matches "$_pf_ver_out" "$_pf_expected_ver"; then
            _pf_ver_status="ok"
        else
            _pf_ver_status="fail"
            _pf_all_ok="false"
        fi

        _pf_tmp_ws=""
        _pf_tmp_db=""
        _pf_out_tmp=""
        _pf_err_tmp=""
        _pf_cleanup() {
            _pf_c_rc=$?
            if [ -n "${_pf_tmp_ws:-}" ] && [ -d "$_pf_tmp_ws" ]; then rm -rf "$_pf_tmp_ws" || true; fi
            if [ -n "${_pf_tmp_db:-}" ] && [ -d "$_pf_tmp_db" ]; then rm -rf "$_pf_tmp_db" || true; fi
            if [ -n "${_pf_out_tmp:-}" ] && [ -f "$_pf_out_tmp" ]; then rm -f "$_pf_out_tmp" || true; fi
            if [ -n "${_pf_err_tmp:-}" ] && [ -f "$_pf_err_tmp" ]; then rm -f "$_pf_err_tmp" || true; fi
            return "$_pf_c_rc"
        }
        _pf_on_int() { exit 130; }
        _pf_on_term() { exit 143; }
        _pf_on_hup() { exit 129; }
        trap _pf_cleanup EXIT
        trap _pf_on_int INT
        trap _pf_on_term TERM
        trap _pf_on_hup HUP

        # Canonicalize and validate all DB and workspace paths BEFORE any cd
        if [ -n "$_pf_slot" ]; then
            _pf_iso_db=$(resolve_isolated_db "$_pf_slot" "$_pf_db_dir") || {
                emit_simple "preflight" "false" "Invalid worker slot: $_pf_slot" "$_pf_as_json"
                return 1
            }
        elif [ -n "$_pf_db_dir" ]; then
            _pf_iso_db=$(resolve_isolated_db "preflight" "$_pf_db_dir") || {
                emit_simple "preflight" "false" "Invalid db_dir or symlink/junction escape at preflight child: $_pf_db_dir" "$_pf_as_json"
                return 1
            }
        else
            _pf_tmp_db=$(mktemp -d "${TMPDIR:-/tmp}/blood-preflight-db-XXXXXX")
            _pf_iso_db="$_pf_tmp_db/preflight"
        fi
        mkdir -p "$(dirname -- "$_pf_iso_db")"

        if [ -n "$_pf_ws" ]; then
            _pf_check_cwd=$(canonicalize_path "$_pf_ws") || {
                emit_simple "preflight" "false" "Workspace not found: $_pf_ws" "$_pf_as_json"
                return 1
            }
        else
            _pf_tmp_ws=$(mktemp -d "${TMPDIR:-/tmp}/blood-preflight-ws-XXXXXX")
            mkdir -p "$_pf_tmp_ws/src"
            printf 'Package { name: "preflight_probe", version: "0.1.0", caps: [] }\n' > "$_pf_tmp_ws/package.blood"
            printf 'pub fn probe() -> i32 { 0 }\n' > "$_pf_tmp_ws/src/lib.blood"
            _pf_check_cwd="$_pf_tmp_ws"
        fi

        _pf_lock_cwd=""
        if [ -f "$_pf_check_cwd/package.lock" ]; then
            _pf_lock_cwd="$_pf_check_cwd"
        elif [ -f "$(dirname -- "$_pf_check_cwd")/package.lock" ]; then
            _pf_lock_cwd="$(dirname -- "$_pf_check_cwd")"
        fi

        _pf_out_tmp=$(mktemp "${TMPDIR:-/tmp}/blood-pf-out-XXXXXX")
        _pf_err_tmp=$(mktemp "${TMPDIR:-/tmp}/blood-pf-err-XXXXXX")

        _pf_fetch_ok="true"
        if [ -n "$_pf_lock_cwd" ]; then
            _pf_chk_rc=0
            (cd "$_pf_lock_cwd" && run_with_timeout 180 "$_pf_resolved" pkg fetch >"$_pf_out_tmp" 2>"$_pf_err_tmp") || _pf_chk_rc=$?
            if [ "$_pf_chk_rc" -ne 0 ]; then
                _pf_fetch_ok="false"
                _pf_chk_status="fail"
                _pf_chk_stage="pkg_fetch"
                _pf_chk_detail="pkg_fetch failed"
                _pf_chk_stdout=$(cat "$_pf_out_tmp" 2>/dev/null || true)
                _pf_chk_stderr=$(cat "$_pf_err_tmp" 2>/dev/null || true)
                _pf_all_ok="false"
            fi
        fi

        if [ "$_pf_fetch_ok" = "true" ]; then
            _pf_chk_rc=0
            (cd "$_pf_check_cwd" && run_with_timeout 240 "$_pf_resolved" check --db "$_pf_iso_db" >"$_pf_out_tmp" 2>"$_pf_err_tmp") || _pf_chk_rc=$?
            _pf_chk_stdout=$(cat "$_pf_out_tmp" 2>/dev/null || true)
            _pf_chk_stderr=$(cat "$_pf_err_tmp" 2>/dev/null || true)
            if [ "$_pf_chk_rc" -eq 0 ]; then
                _pf_chk_status="ok"
            else
                _pf_chk_status="fail"
                _pf_all_ok="false"
            fi
        fi
    else
        _pf_all_ok="false"
    fi

    _pf_chk_cwd_json="$_pf_check_cwd"
    if [ "$_pf_chk_stage" = "pkg_fetch" ] && [ -n "$_pf_lock_cwd" ]; then
        _pf_chk_cwd_json="$_pf_lock_cwd"
    fi
    _pf_chk_extra_fields=""
    if [ -n "$_pf_chk_stage" ]; then
        _pf_chk_extra_fields=$(printf ', "stage": "%s"' "$(json_escape "$_pf_chk_stage")")
    fi
    if [ -n "$_pf_lock_cwd" ]; then
        _pf_chk_extra_fields=$(printf '%s, "pkg_fetch_cwd": "%s"' "$_pf_chk_extra_fields" "$(json_escape "$_pf_lock_cwd")")
    fi
    _pf_ver_bin_field=""
    if [ -n "$_pf_resolved" ]; then
        _pf_ver_bin_field=$(printf ', "blood_bin": "%s"' "$(json_escape "$_pf_resolved")")
    fi

    _pf_extra=$(printf ',\n  "checks": {\n    "vcruntime": {"status": "not_applicable"},\n    "clang": {"status": "%s", "version": "%s", "detail": "%s"},\n    "blood_version": {"status": "%s"%s, "expected": "%s", "output": "%s", "returncode": %s},\n    "blood_check": {"status": "%s", "cwd": "%s", "db": "%s", "returncode": %s, "stdout": "%s", "stderr": "%s", "detail": "%s"%s}\n  }' \
        "$_pf_clang_status" "$(json_escape "$_pf_clang_ver")" "$(json_escape "$_pf_clang_detail")" \
        "$_pf_ver_status" "$_pf_ver_bin_field" "$(json_escape "$_pf_expected_ver")" "$(json_escape "$_pf_ver_out")" "$_pf_ver_rc" \
        "$_pf_chk_status" "$(json_escape "$_pf_chk_cwd_json")" "$(json_escape "$_pf_iso_db")" "$_pf_chk_rc" "$(json_escape "$_pf_chk_stdout")" "$(json_escape "$_pf_chk_stderr")" "$(json_escape "$_pf_chk_detail")" "$_pf_chk_extra_fields")
    if [ "$_pf_all_ok" = "true" ]; then
        emit_simple "preflight" "true" "Preflight passed" "$_pf_as_json" "$_pf_extra"
        return 0
    else
        emit_simple "preflight" "false" "Preflight failed" "$_pf_as_json" "$_pf_extra"
        return 1
    fi
}

print_env_cmd() {
    _pe_dest="$1"
    _pe_bin_in="$2"
    _pe_plat_in="$3"
    _pe_db_dir="$4"
    _pe_slot="$5"
    _pe_lockfile="$6"
    _pe_gh_env="$7"
    _pe_as_json="$8"

    if [ -n "$_pe_plat_in" ]; then
        _pe_plat=$(validate_platform "$_pe_plat_in") || {
            emit_simple "print-env" "false" "Unsupported or unpinned platform: $_pe_plat_in" "$_pe_as_json"
            return 1
        }
    else
        _pe_plat=$(detect_platform) || {
            emit_simple "print-env" "false" "Unsupported host platform" "$_pe_as_json"
            return 1
        }
    fi

    if [ ! -f "$_pe_lockfile" ]; then
        emit_simple "print-env" "false" "Lockfile not found: $_pe_lockfile" "$_pe_as_json"
        return 1
    fi
    if ! lockfile_query "$_pe_lockfile" "validate" >/dev/null 2>&1; then
        emit_simple "print-env" "false" "Invalid lockfile JSON structure: $_pe_lockfile" "$_pe_as_json"
        return 1
    fi
    if ! lockfile_query "$_pe_lockfile" "has-platform" "$_pe_plat" >/dev/null 2>&1; then
        emit_simple "print-env" "false" "Platform '$_pe_plat' not found in lockfile" "$_pe_as_json"
        return 1
    fi

    _pe_bin_rel=$(lockfile_query "$_pe_lockfile" "platform" "$_pe_plat" "binary_relpath" 2>/dev/null || true)
    _pe_std_rel=$(lockfile_query "$_pe_lockfile" "platform" "$_pe_plat" "std_store_relpath" 2>/dev/null || true)
    [ -n "$_pe_bin_rel" ] || _pe_bin_rel="blood"
    [ -n "$_pe_std_rel" ] || _pe_std_rel="std-store"
    _pe_ver=$(read_pinned_version "$_pe_lockfile")

    _pe_blood_bin=""
    _pe_std_store=""
    if [ -n "$_pe_dest" ]; then
        _pe_blood_bin="${_pe_dest%/}/$_pe_bin_rel"
        _pe_std_store="${_pe_dest%/}/$_pe_std_rel"
    else
        _pe_blood_bin=$(resolve_blood_bin "$_pe_bin_in")
    fi

    _pe_iso_db=""
    if [ -n "$_pe_slot" ]; then
        _pe_iso_db=$(resolve_isolated_db "$_pe_slot" "$_pe_db_dir") || {
            emit_simple "print-env" "false" "Unsafe worker_slot: $_pe_slot" "$_pe_as_json"
            return 1
        }
    elif [ -n "$_pe_db_dir" ]; then
        _pe_iso_db=$(canonicalize_path "$_pe_db_dir") || _pe_iso_db="$_pe_db_dir"
    fi

    if [ "$_pe_gh_env" = "1" ] && [ -n "$_pe_blood_bin" ]; then
        if [ -n "${GITHUB_ENV:-}" ]; then
            printf 'BLOOD_BIN=%s\n' "$_pe_blood_bin" >> "$GITHUB_ENV"
            [ -n "$_pe_std_store" ] && printf 'BLOOD_STD_STORE=%s\n' "$_pe_std_store" >> "$GITHUB_ENV"
        fi
        if [ -n "${GITHUB_PATH:-}" ]; then
            printf '%s\n' "$(dirname -- "$_pe_blood_bin")" >> "$GITHUB_PATH"
        fi
    fi

    if [ "$_pe_as_json" = "1" ]; then
        _pe_extra=$(printf ',\n  "platform": "%s",\n  "version": "%s",\n  "blood_bin": "%s",\n  "std_store": "%s",\n  "blood_db": "%s"' \
            "$(json_escape "$_pe_plat")" "$(json_escape "$_pe_ver")" "$(json_escape "$_pe_blood_bin")" "$(json_escape "$_pe_std_store")" "$(json_escape "$_pe_iso_db")")
        emit_simple "print-env" "true" "Resolved Blood environment for $_pe_plat ($_pe_ver)" "1" "$_pe_extra"
    else
        [ -n "$_pe_blood_bin" ] && printf 'BLOOD_BIN=%s\n' "$_pe_blood_bin"
        [ -n "$_pe_std_store" ] && printf 'BLOOD_STD_STORE=%s\n' "$_pe_std_store"
        printf 'BLOOD_VERSION=%s\n' "$_pe_ver"
        printf 'BLOOD_PLATFORM=%s\n' "$_pe_plat"
        [ -n "$_pe_iso_db" ] && printf 'BLOOD_DB=%s\n' "$_pe_iso_db"
    fi
    return 0
}

cache_prune_cmd() {
    _cp_bin_in="$1"
    _cp_max_gb="$2"
    _cp_dry_run="$3"
    _cp_as_json="$4"

    _cp_resolved=$(resolve_blood_bin "$_cp_bin_in")
    if [ -z "$_cp_resolved" ]; then
        emit_simple "cache-prune" "false" "blood binary not found (pass --blood-bin, set BLOOD_BIN, or add to PATH)" "$_cp_as_json"
        return 1
    fi

    _cp_out_tmp=$(mktemp "${TMPDIR:-/tmp}/blood-cp-out-XXXXXX")
    _cp_err_tmp=$(mktemp "${TMPDIR:-/tmp}/blood-cp-err-XXXXXX")

    set -- cache prune
    _cp_argv_json=$(printf '["%s", "cache", "prune"' "$(json_escape "$_cp_resolved")")
    if [ -n "$_cp_max_gb" ]; then
        set -- "$@" --max-gb "$_cp_max_gb"
        _cp_argv_json=$(printf '%s, "--max-gb", "%s"' "$_cp_argv_json" "$(json_escape "$_cp_max_gb")")
    fi
    if [ "$_cp_dry_run" = "1" ]; then
        set -- "$@" --dry-run
        _cp_argv_json=$(printf '%s, "--dry-run"' "$_cp_argv_json")
    fi
    _cp_argv_json="${_cp_argv_json}]"

    _cp_rc=0
    run_with_timeout 120 "$_cp_resolved" "$@" >"$_cp_out_tmp" 2>"$_cp_err_tmp" || _cp_rc=$?
    _cp_stdout=$(cat "$_cp_out_tmp" 2>/dev/null || true)
    _cp_stderr=$(cat "$_cp_err_tmp" 2>/dev/null || true)
    rm -f "$_cp_out_tmp" "$_cp_err_tmp"

    _cp_extra=$(printf ',\n  "argv": %s,\n  "returncode": %s,\n  "stdout": "%s",\n  "stderr": "%s"' \
        "$_cp_argv_json" "$_cp_rc" "$(json_escape "$_cp_stdout")" "$(json_escape "$_cp_stderr")")
    if [ "$_cp_rc" -eq 0 ]; then
        emit_simple "cache-prune" "true" "Cache prune succeeded" "$_cp_as_json" "$_cp_extra"
        return 0
    else
        emit_simple "cache-prune" "false" "Cache prune failed (exit $_cp_rc)" "$_cp_as_json" "$_cp_extra"
        return 1
    fi
}

hazard_scan_cmd() {
    _hs_root="$1"
    _hs_extra_list="$2"
    _hs_as_json="$3"
    _hs_fsub="doc""tor"

    _hs_findings_file=$(mktemp "${TMPDIR:-/tmp}/blood-haz-findings-XXXXXX")
    _hs_targets_file=$(mktemp "${TMPDIR:-/tmp}/blood-haz-targets-XXXXXX")
    _hs_seen_file=$(mktemp "${TMPDIR:-/tmp}/blood-haz-seen-XXXXXX")
    _hs_cleanup() {
        _hs_c_rc=$?
        rm -f "$_hs_findings_file" "$_hs_targets_file" "$_hs_seen_file" || true
        if [ -n "${OPT_EXTRA_TARGETS:-}" ] && [ -f "$OPT_EXTRA_TARGETS" ]; then rm -f "$OPT_EXTRA_TARGETS" || true; fi
        return "$_hs_c_rc"
    }
    _hs_on_int() { exit 130; }
    _hs_on_term() { exit 143; }
    _hs_on_hup() { exit 129; }
    trap _hs_cleanup EXIT
    trap _hs_on_int INT
    trap _hs_on_term TERM
    trap _hs_on_hup HUP

    _hs_root_abs="$_hs_root"
    if [ -d "$_hs_root" ]; then
        _hs_root_abs=$(canonicalize_path "$_hs_root") || _hs_root_abs="$_hs_root"

        # 1-3: Scan .blood files for unsafe-in-non-ffi, unseeded-map, unaudited-crypto
        find "$_hs_root_abs" -type f -name '*.blood' | LC_ALL=C sort > "$_hs_targets_file"
        while IFS= read -r _hs_bf; do
            [ -n "$_hs_bf" ] || continue
            _hs_rel="${_hs_bf#"$_hs_root_abs"}"
            _hs_rel="${_hs_rel#/}"
            _hs_in_non_ffi="0"
            case "/$(dirname -- "$_hs_rel")/" in
                */kernel/*|*/hooks/*|*/bus_comms/*|*/autopilot/*|*/cli/*) _hs_in_non_ffi="1" ;;
            esac
            _hs_is_pkg="0"
            if [ "$(basename -- "$_hs_bf")" = "package.blood" ]; then
                _hs_is_pkg="1"
            fi

            awk -v fpath="$_hs_bf" -v in_non_ffi="$_hs_in_non_ffi" -v is_pkg="$_hs_is_pkg" '
                function strip_blood_comment(line,   i, n, ch, in_str, esc) {
                    in_str = 0; esc = 0; n = length(line)
                    for (i = 1; i <= n; i++) {
                        ch = substr(line, i, 1)
                        if (in_str) {
                            if (esc) esc = 0
                            else if (ch == "\\") esc = 1
                            else if (ch == "\"") in_str = 0
                        } else {
                            if (ch == "\"") in_str = 1
                            else if (ch == "/" && i < n && substr(line, i + 1, 1) == "/") {
                                return substr(line, 1, i - 1)
                            }
                        }
                    }
                    return line
                }
                function allow_unseeded(raw,   m, rest) {
                    if (match(raw, /\/\/[[:space:]]*blood-hazard-allow:[[:space:]]*unseeded-map([[:space:]]*:[[:space:]]*|[[:space:]]+)/)) {
                        rest = substr(raw, RSTART + RLENGTH)
                        gsub(/^[[:space:]]+|[[:space:]]+$/, "", rest)
                        if (length(rest) > 0) return 1
                    }
                    return 0
                }
                function has_unseeded_map(code,   s, idx, after, before) {
                    s = code
                    while (match(s, /std\.(Map|Set|OrderedMap)/)) {
                        before = (RSTART > 1) ? substr(s, RSTART - 1, 1) : ""
                        after = (RSTART + RLENGTH <= length(s)) ? substr(s, RSTART + RLENGTH, 1) : ""
                        if ((before == "" || before !~ /[A-Za-z0-9_]/) && (after == "" || after !~ /[A-Za-z0-9_]/)) {
                            return 1
                        }
                        s = substr(s, RSTART + 1)
                    }
                    return 0
                }
                function has_unaudited_import(code,   s, before, after, rest) {
                    s = code
                    while (match(s, /std\.crypto/)) {
                        before = (RSTART > 1) ? substr(s, RSTART - 1, 1) : ""
                        rest = substr(s, RSTART + RLENGTH)
                        after = (length(rest) > 0) ? substr(rest, 1, 1) : ""
                        if ((before == "" || before !~ /[A-Za-z0-9_]/) && (after == "" || after !~ /[A-Za-z0-9_]/)) {
                            if (rest !~ /^\.SipKey([^A-Za-z0-9_]|$)/) return 1
                        }
                        s = substr(s, RSTART + 1)
                    }
                    s = code
                    while (match(s, /pkg\/(tls|merkle|jwt|bls|kzg|secp256k1)/)) {
                        before = (RSTART > 1) ? substr(s, RSTART - 1, 1) : ""
                        after = (RSTART + RLENGTH <= length(s)) ? substr(s, RSTART + RLENGTH, 1) : ""
                        if ((before == "" || before !~ /[A-Za-z0-9_]/) && (after == "" || after !~ /[A-Za-z0-9_]/)) {
                            return 1
                        }
                        s = substr(s, RSTART + 1)
                    }
                    return 0
                }
                function emit_f(rule, line, detail) {
                    gsub(/\t/, " ", detail)
                    gsub(/\r/, "", detail)
                    printf "%s\t%s\t%d\t%s\n", rule, fpath, line, detail
                }
                {
                    raw_lines[NR] = $0
                    code_lines[NR] = strip_blood_comment($0)
                }
                END {
                    if (is_pkg == "1") {
                        full = ""
                        for (i = 1; i <= NR; i++) {
                            if (i > 1) full = full "\n"
                            full = full code_lines[i]
                        }
                        rem = full
                        offset = 0
                        while (match(rem, /Dep[[:space:]]*\{([^}]*[^A-Za-z0-9_])?name[[:space:]]*:[[:space:]]*["\047](tls|merkle|jwt|bls|kzg|secp256k1)["\047]/)) {
                            chunk = substr(rem, RSTART, RLENGTH)
                            pre = substr(full, 1, offset + RSTART - 1)
                            ln = gsub(/\n/, "\n", pre) + 1
                            depname = chunk
                            sub(/^.*name[[:space:]]*:[[:space:]]*["\047]/, "", depname)
                            sub(/["\047].*$/, "", depname)
                            emit_f("unaudited-crypto", ln, "Unaudited Blood crypto dependency \047" depname "\047 in package.blood")
                            offset += RSTART + RLENGTH - 1
                            rem = substr(rem, RSTART + RLENGTH)
                        }
                    }

                    for (i = 1; i <= NR; i++) {
                        code = code_lines[i]
                        trimmed = code
                        gsub(/^[[:space:]]+|[[:space:]]+$/, "", trimmed)
                        if (trimmed == "") continue

                        if (in_non_ffi == "1" && index(code, "std.Unsafe") > 0) {
                            emit_f("unsafe-in-non-ffi", i, "Forbidden std.Unsafe usage in non-FFI crate")
                        }
                        if (has_unseeded_map(code)) {
                            ok_allow = allow_unseeded(raw_lines[i])
                            if (!ok_allow && i > 1) ok_allow = allow_unseeded(raw_lines[i - 1])
                            if (!ok_allow) {
                                emit_f("unseeded-map", i, "Unseeded std.Map/Set/OrderedMap detected; use std.SecureMap or add // blood-hazard-allow: unseeded-map: <reason>")
                            }
                        }
                        if (has_unaudited_import(code)) {
                            emit_f("unaudited-crypto", i, "Unaudited Blood crypto/TLS reference: " trimmed)
                        }
                    }
                }
            ' "$_hs_bf" >> "$_hs_findings_file"
        done < "$_hs_targets_file"

        # 4: kernel/package.blood must declare caps: [] in non-comment code
        if [ -d "$_hs_root_abs/kernel" ]; then
            _hs_kpkg="$_hs_root_abs/kernel/package.blood"
            if [ ! -f "$_hs_kpkg" ]; then
                printf 'kernel-missing-caps\t%s\t1\tkernel/ exists but kernel/package.blood is missing\n' "$_hs_kpkg" >> "$_hs_findings_file"
            else
                if ! awk '
                    function strip_c(line,   i, n, ch, in_str, esc) {
                        in_str = 0; esc = 0; n = length(line)
                        for (i = 1; i <= n; i++) {
                            ch = substr(line, i, 1)
                            if (in_str) {
                                if (esc) esc = 0
                                else if (ch == "\\") esc = 1
                                else if (ch == "\"") in_str = 0
                            } else {
                                if (ch == "\"") in_str = 1
                                else if (ch == "/" && i < n && substr(line, i + 1, 1) == "/") {
                                    return substr(line, 1, i - 1)
                                }
                            }
                        }
                        return line
                    }
                    { full = full "\n" strip_c($0) }
                    END {
                        if (full ~ /(^|[^A-Za-z0-9_])caps[[:space:]]*:[[:space:]]*\[[[:space:]]*\]/) exit 0
                        exit 1
                    }
                ' "$_hs_kpkg"; then
                    printf 'kernel-missing-caps\t%s\t1\tkernel/package.blood must explicitly declare caps: []\n' "$_hs_kpkg" >> "$_hs_findings_file"
                fi
            fi
        fi
    fi

    # 5: Collect script targets (.py, .sh, .ps1, .yml, .yaml) from root + --workflow + --scripts
    : > "$_hs_targets_file"
    if [ -d "$_hs_root_abs" ]; then
        find "$_hs_root_abs" -type f \( -name '*.py' -o -name '*.sh' -o -name '*.ps1' -o -name '*.yml' -o -name '*.yaml' \) | LC_ALL=C sort >> "$_hs_targets_file"
    fi
    if [ -n "$_hs_extra_list" ] && [ -f "$_hs_extra_list" ]; then
        while IFS= read -r _hs_ex; do
            [ -n "$_hs_ex" ] || continue
            _hs_ex_abs=$(canonicalize_path "$_hs_ex" 2>/dev/null || printf '%s' "$_hs_ex")
            if [ -f "$_hs_ex_abs" ]; then
                printf '%s\n' "$_hs_ex_abs" >> "$_hs_targets_file"
            elif [ -d "$_hs_ex_abs" ]; then
                find "$_hs_ex_abs" -type f \( -name '*.py' -o -name '*.sh' -o -name '*.ps1' -o -name '*.yml' -o -name '*.yaml' \) | LC_ALL=C sort >> "$_hs_targets_file"
            fi
        done < "$_hs_extra_list"
    fi

    : > "$_hs_seen_file"
    while IFS= read -r _hs_sp; do
        [ -n "$_hs_sp" ] || continue
        if grep -Fxq -- "$_hs_sp" "$_hs_seen_file" 2>/dev/null; then
            continue
        fi
        printf '%s\n' "$_hs_sp" >> "$_hs_seen_file"

        case "$_hs_sp" in
            *.py|*.PY)
                awk -v fpath="$_hs_sp" -v subc="$_hs_fsub" '
                    function strip_hash(line,   i, n, ch, in_s, in_d, esc) {
                        in_s = 0; in_d = 0; esc = 0; n = length(line)
                        for (i = 1; i <= n; i++) {
                            ch = substr(line, i, 1)
                            if (in_s) {
                                if (esc) esc = 0
                                else if (ch == "\\") esc = 1
                                else if (ch == "\047") in_s = 0
                            } else if (in_d) {
                                if (esc) esc = 0
                                else if (ch == "\\") esc = 1
                                else if (ch == "\"") in_d = 0
                            } else {
                                if (ch == "\047") in_s = 1
                                else if (ch == "\"") in_d = 1
                                else if (ch == "#") return substr(line, 1, i - 1)
                            }
                        }
                        return line
                    }
                    function is_str_prefix(ch) {
                        return (ch == "r" || ch == "R" || ch == "u" || ch == "U" || ch == "b" || ch == "B" || ch == "f" || ch == "F")
                    }
                    function fold_py_strings(expr,   out, i, len, c, qstart, is_start, prev_w, merged, cur, q, is_tri, esc, np, nq) {
                        out = ""
                        i = 1
                        len = length(expr)
                        while (i <= len) {
                            c = substr(expr, i, 1)
                            is_start = 0
                            qstart = i
                            if (c == "\"" || c == "\047") {
                                is_start = 1
                            } else if (is_str_prefix(c)) {
                                prev_w = (i > 1 && substr(expr, i - 1, 1) ~ /[A-Za-z0-9_]/)
                                if (!prev_w) {
                                    if (i + 1 <= len && (substr(expr, i + 1, 1) == "\"" || substr(expr, i + 1, 1) == "\047")) {
                                        is_start = 1; qstart = i + 1
                                    } else if (i + 2 <= len && is_str_prefix(substr(expr, i + 1, 1)) && (substr(expr, i + 2, 1) == "\"" || substr(expr, i + 2, 1) == "\047")) {
                                        is_start = 1; qstart = i + 2
                                    }
                                }
                            }
                            if (!is_start) {
                                out = out c
                                i++
                                continue
                            }
                            merged = ""
                            cur = qstart
                            while (1) {
                                q = substr(expr, cur, 1)
                                is_tri = (cur + 2 <= len && substr(expr, cur + 1, 1) == q && substr(expr, cur + 2, 1) == q)
                                cur += (is_tri ? 3 : 1)
                                esc = 0
                                while (cur <= len) {
                                    c = substr(expr, cur, 1)
                                    if (esc) {
                                        merged = merged "\\" c
                                        esc = 0
                                        cur++
                                    } else if (c == "\\") {
                                        esc = 1
                                        cur++
                                    } else if (is_tri && c == q && cur + 2 <= len && substr(expr, cur + 1, 1) == q && substr(expr, cur + 2, 1) == q) {
                                        cur += 3
                                        break
                                    } else if (!is_tri && c == q) {
                                        cur++
                                        break
                                    } else {
                                        if (c == "\"") merged = merged "\\\""
                                        else merged = merged c
                                        cur++
                                    }
                                }
                                np = cur
                                while (np <= len && substr(expr, np, 1) ~ /[ \t\r\n]/) np++
                                nq = 0
                                if (np <= len) {
                                    c = substr(expr, np, 1)
                                    if (c == "\"" || c == "\047") {
                                        nq = np
                                    } else if (is_str_prefix(c)) {
                                        if (np + 1 <= len && (substr(expr, np + 1, 1) == "\"" || substr(expr, np + 1, 1) == "\047")) nq = np + 1
                                        else if (np + 2 <= len && is_str_prefix(substr(expr, np + 1, 1)) && (substr(expr, np + 2, 1) == "\"" || substr(expr, np + 2, 1) == "\047")) nq = np + 2
                                    }
                                }
                                if (nq > 0) { cur = nq; continue }
                                break
                            }
                            out = out "\"" merged "\""
                            i = cur
                        }
                        return out
                    }
                    {
                        if (NR > 1) full = full "\n"
                        full = full strip_hash($0)
                    }
                    END {
                        rem = full
                        off = 0
                        while (match(rem, /(run|Popen|call|check_call|check_output|system)[[:space:]]*\(/)) {
                            call_pos = off + RSTART
                            prev = (call_pos > 1) ? substr(full, call_pos - 1, 1) : ""
                            start_arg = call_pos + RLENGTH
                            if (prev == "" || prev !~ /[A-Za-z0-9_]/) {
                                depth = 1; in_s = 0; in_d = 0; esc = 0; arg_end = 0
                                flen = length(full)
                                for (p = start_arg; p <= flen && depth > 0; p++) {
                                    ch = substr(full, p, 1)
                                    if (in_s) {
                                        if (esc) esc = 0
                                        else if (ch == "\\") esc = 1
                                        else if (ch == "\047") in_s = 0
                                    } else if (in_d) {
                                        if (esc) esc = 0
                                        else if (ch == "\\") esc = 1
                                        else if (ch == "\"") in_d = 0
                                    } else {
                                        if (ch == "\047") in_s = 1
                                        else if (ch == "\"") in_d = 1
                                        else if (ch == "(" || ch == "[" || ch == "{") depth++
                                        else if (ch == ")" || ch == "]" || ch == "}") {
                                            depth--
                                            if (depth == 0) { arg_end = p; break }
                                        } else if (ch == "," && depth == 1) {
                                            arg_end = p
                                            break
                                        }
                                    }
                                }
                                if (arg_end > start_arg) {
                                    farg = fold_py_strings(substr(full, start_arg, arg_end - start_arg))
                                    gsub(/^[[:space:]]+|[[:space:]]+$/, "", farg)
                                    flagged = 0
                                    fc = substr(farg, 1, 1)
                                    lc = substr(farg, length(farg), 1)
                                    if ((fc == "[" && lc == "]") || (fc == "(" && lc == ")")) {
                                        if (farg ~ ("[\"\047]" subc "[\"\047]") && tolower(farg) ~ /blood/) {
                                            flagged = 1
                                        }
                                    } else if (farg ~ /^[rRuUbBfF]*[\"\047]/) {
                                        if (tolower(farg) ~ ("(blood(\\.exe)?|blood_bin)[[:space:]\"\047}\\$]+" subc "([^a-z0-9_]|$)")) {
                                            flagged = 1
                                        }
                                    }
                                    if (flagged) {
                                        pre = substr(full, 1, call_pos - 1)
                                        ln = gsub(/\n/, "\n", pre) + 1
                                        printf "forbidden-blood-doctor\t%s\t%d\tForbidden blood %s invocation in .py script\n", fpath, ln, subc
                                    }
                                }
                            }
                            off += RSTART
                            rem = substr(rem, RSTART + 1)
                        }
                    }
                ' "$_hs_sp" >> "$_hs_findings_file"
                ;;
            *)
                awk -v fpath="$_hs_sp" -v subc="$_hs_fsub" '
                    /^[[:space:]]*$/ || /^[[:space:]]*#/ { next }
                    {
                        code = $0
                        sub(/#.*$/, "", code)
                        low = tolower(code)
                        if (low ~ ("(^|[[:space:];&|(\"\047/\\\\])(blood(\\.exe)?|[\"\047]?\\$\\{?blood_bin\\}?[\"\047]?|[\"\047]?\\$\\{\\{[[:space:]]*env\\.blood_bin[[:space:]]*\\}\\}[\"\047]?)[[:space:]]+" subc "([^a-z0-9_]|$)")) {
                            gsub(/^[[:space:]]+|[[:space:]]+$/, "", code)
                            gsub(/\t/, " ", code)
                            gsub(/\r/, "", code)
                            printf "forbidden-blood-doctor\t%s\t%d\tForbidden blood %s invocation: %s\n", fpath, FNR, subc, code
                        }
                    }
                ' "$_hs_sp" >> "$_hs_findings_file"
                ;;
        esac
    done < "$_hs_targets_file"

    _hs_count=$(wc -l < "$_hs_findings_file" | tr -d ' \t\r\n')
    [ -n "$_hs_count" ] || _hs_count=0

    if [ "$_hs_as_json" = "1" ]; then
        _hs_arr=$(LC_ALL=C awk -F '\t' '
            BEGIN {
                for (i = 1; i < 32; i++) {
                    ch = sprintf("%c", i)
                    if (i == 8) esc[ch] = "\\b"
                    else if (i == 9) esc[ch] = "\\t"
                    else if (i == 10) esc[ch] = "\\n"
                    else if (i == 12) esc[ch] = "\\f"
                    else if (i == 13) esc[ch] = "\\r"
                    else esc[ch] = sprintf("\\u%04x", i)
                }
                esc["\\"] = "\\\\"
                esc["\""] = "\\\""
                printf "["
            }
            function je(s,   out, i, n, c) {
                out = ""
                n = length(s)
                for (i = 1; i <= n; i++) {
                    c = substr(s, i, 1)
                    if (c in esc) out = out esc[c]
                    else out = out c
                }
                return out
            }
            {
                if (NR > 1) printf ","
                printf "\n    {\"rule\": \"%s\", \"file\": \"%s\", \"line\": %d, \"detail\": \"%s\"}", je($1), je($2), $3 + 0, je($4)
            }
            END {
                if (NR > 0) printf "\n  "
                printf "]"
            }
        ' "$_hs_findings_file")
        _hs_extra=$(printf ',\n  "root": "%s",\n  "finding_count": %s,\n  "findings": %s' \
            "$(json_escape "$_hs_root_abs")" "$_hs_count" "$_hs_arr")
    else
        _hs_extra=""
    fi

    if [ "$_hs_count" -eq 0 ]; then
        emit_simple "hazard-scan" "true" "No hazards detected" "$_hs_as_json" "$_hs_extra"
        return 0
    else
        emit_simple "hazard-scan" "false" "Detected $_hs_count hazard(s)" "$_hs_as_json" "$_hs_extra"
        return 1
    fi
}

upgrade_diff_cmd() {
    _ud_diff="$1"
    _ud_src="$2"
    _ud_out="$3"
    _ud_from_in="$4"
    _ud_to_in="$5"
    _ud_as_json="$6"

    if [ ! -f "$_ud_diff" ]; then
        emit_simple "upgrade-diff" "false" "Diff file not found: $_ud_diff" "$_ud_as_json"
        return 1
    fi

    _ud_parsed=$(mktemp "${TMPDIR:-/tmp}/blood-ud-parsed-XXXXXX")
    _ud_impacts=$(mktemp "${TMPDIR:-/tmp}/blood-ud-impacts-XXXXXX")
    _ud_bfiles=$(mktemp "${TMPDIR:-/tmp}/blood-ud-bfiles-XXXXXX")
    _ud_cleanup() {
        _ud_c_rc=$?
        rm -f "$_ud_parsed" "$_ud_impacts" "$_ud_bfiles" || true
        return "$_ud_c_rc"
    }
    _ud_on_int() { exit 130; }
    _ud_on_term() { exit 143; }
    _ud_on_hup() { exit 129; }
    trap _ud_cleanup EXIT
    trap _ud_on_int INT
    trap _ud_on_term TERM
    trap _ud_on_hup HUP

    _ud_sep=$(printf '\037')
    _ud_meta=$(awk -v outp="$_ud_parsed" -v sep="$_ud_sep" '
        BEGIN { sec = ""; from_v = ""; to_v = ""; n_rem = 0; n_chg = 0; n_add = 0 }
        {
            line = $0
            sub(/^[[:space:]]+/, "", line)
            sub(/[[:space:]]+$/, "", line)
            if (line == "") next
            if (line ~ /^#[[:space:]]*api-diff:/) {
                s = line
                sub(/^#[[:space:]]*api-diff:[[:space:]]*/, "", s)
                split(s, parts, /[[:space:]]*->[[:space:]]*/)
                from_v = parts[1]
                to_v = parts[2]
                sub(/[[:space:]].*$/, "", to_v)
                next
            }
            low = tolower(line)
            if (low ~ /^## removed/) { sec = "removed"; next }
            if (low ~ /^## changed/) { sec = "changed"; next }
            if (low ~ /^## added/) { sec = "added"; next }
            if (sec != "" && (substr(line, 1, 2) == "- " || substr(line, 1, 2) == "* " || substr(line, 1, 2) == "+ ")) {
                sig = substr(line, 3)
                sub(/^[[:space:]]+/, "", sig)
                gsub(/\r/, "", sig)
                work = sig
                sub(/^pub[[:space:]]+/, "", work)
                if (match(work, /^(fn|const|enum|struct|type|trait|mod|static)[[:space:]]+[A-Za-z_][A-Za-z0-9_]*/)) {
                    tok = substr(work, RSTART, RLENGTH)
                    split(tok, kv, /[[:space:]]+/)
                    kind = kv[1]
                    sym = kv[2]
                    if (sec == "removed") {
                        n_rem++
                        printf "removed%s%s%s%s%s%s\n", sep, kind, sep, sym, sep, sig >> outp
                    } else if (sec == "changed") {
                        n_chg++
                        printf "changed%s%s%s%s%s%s\n", sep, kind, sep, sym, sep, sig >> outp
                    } else if (sec == "added") {
                        n_add++
                    }
                }
            }
        }
        END {
            printf "%s%s%s%s%d%s%d%s%d\n", from_v, sep, to_v, sep, n_rem, sep, n_chg, sep, n_add
        }
    ' "$_ud_diff")

    _ud_p_from=$(printf '%s' "$_ud_meta" | awk -F "$_ud_sep" '{print $1}')
    _ud_p_to=$(printf '%s' "$_ud_meta" | awk -F "$_ud_sep" '{print $2}')
    _ud_n_rem=$(printf '%s' "$_ud_meta" | awk -F "$_ud_sep" '{print $3}')
    _ud_n_chg=$(printf '%s' "$_ud_meta" | awk -F "$_ud_sep" '{print $4}')
    _ud_n_add=$(printf '%s' "$_ud_meta" | awk -F "$_ud_sep" '{print $5}')

    _ud_vfrom="${_ud_from_in:-${_ud_p_from:-unknown}}"
    _ud_vto="${_ud_to_in:-${_ud_p_to:-unknown}}"

    _ud_src_abs="$_ud_src"
    : > "$_ud_bfiles"
    if [ -d "$_ud_src" ]; then
        _ud_src_abs=$(canonicalize_path "$_ud_src") || _ud_src_abs="$_ud_src"
        find "$_ud_src_abs" -type f -name '*.blood' | LC_ALL=C sort > "$_ud_bfiles"
    fi

    : > "$_ud_impacts"
    _ud_impact_count=0
    if [ -s "$_ud_parsed" ] && [ -s "$_ud_bfiles" ]; then
        while IFS="$_ud_sep" read -r _ud_change _ud_kind _ud_sym _ud_sig; do
            [ -n "$_ud_sym" ] || continue
            _ud_hits_for_sym=""
            _ud_hit_cnt=0
            while IFS= read -r _ud_bf; do
                [ -n "$_ud_bf" ] || continue
                _ud_rel="${_ud_bf#"$_ud_src_abs"}"
                _ud_rel="${_ud_rel#/}"
                _ud_bhits=$(awk -v sym="$_ud_sym" -v rel="$_ud_rel" -v sep="$_ud_sep" '
                    function strip_c(line,   i, n, ch, in_str, esc) {
                        in_str = 0; esc = 0; n = length(line)
                        for (i = 1; i <= n; i++) {
                            ch = substr(line, i, 1)
                            if (in_str) {
                                if (esc) esc = 0
                                else if (ch == "\\") esc = 1
                                else if (ch == "\"") in_str = 0
                            } else {
                                if (ch == "\"") in_str = 1
                                else if (ch == "/" && i < n && substr(line, i + 1, 1) == "/") {
                                    return substr(line, 1, i - 1)
                                }
                            }
                        }
                        return line
                    }
                    function has_word(s, w,   st, idx, pos, wlen, slen, b, a) {
                        wlen = length(w); slen = length(s); st = 1
                        while (st <= slen) {
                            idx = index(substr(s, st), w)
                            if (idx == 0) return 0
                            pos = st + idx - 1
                            b = (pos > 1) ? substr(s, pos - 1, 1) : ""
                            a = (pos + wlen <= slen) ? substr(s, pos + wlen, 1) : ""
                            if ((b == "" || b !~ /[A-Za-z0-9_]/) && (a == "" || a !~ /[A-Za-z0-9_]/)) return 1
                            st = pos + 1
                        }
                        return 0
                    }
                    {
                        code = strip_c($0)
                        if (has_word(code, sym)) {
                            snip = $0
                            gsub(/^[[:space:]]+|[[:space:]]+$/, "", snip)
                            gsub(/\r/, "", snip)
                            printf "%s%s%d%s%s\n", rel, sep, FNR, sep, snip
                        }
                    }
                ' "$_ud_bf")
                if [ -n "$_ud_bhits" ]; then
                    if [ -z "$_ud_hits_for_sym" ]; then
                        _ud_hits_for_sym="$_ud_bhits"
                    else
                        _ud_hits_for_sym="${_ud_hits_for_sym}
${_ud_bhits}"
                    fi
                fi
            done < "$_ud_bfiles"

            if [ -n "$_ud_hits_for_sym" ]; then
                _ud_impact_count=$((_ud_impact_count + 1))
                _ud_hit_cnt=$(printf '%s\n' "$_ud_hits_for_sym" | wc -l | tr -d ' \t\r\n')
                printf 'IMP%s%s%s%s%s%s%s%s%s%s\n' "$_ud_sep" "$_ud_change" "$_ud_sep" "$_ud_kind" "$_ud_sep" "$_ud_sym" "$_ud_sep" "$_ud_sig" "$_ud_sep" "$_ud_hit_cnt" >> "$_ud_impacts"
                printf '%s\n' "$_ud_hits_for_sym" | awk -v sep="$_ud_sep" '{ printf "HIT%s%s\n", sep, $0 }' >> "$_ud_impacts"
            fi
        done < "$_ud_parsed"
    fi

    mkdir -p "$_ud_out"
    _ud_out_abs=$(canonicalize_path "$_ud_out") || _ud_out_abs="$_ud_out"
    _ud_summary="$_ud_out_abs/api-diff.txt"
    _ud_guide="$_ud_out_abs/UPGRADE.md"

    {
        printf '# api-diff: %s -> %s\n' "$_ud_vfrom" "$_ud_vto"
        printf '# removed: %s, changed: %s, added: %s\n' "$_ud_n_rem" "$_ud_n_chg" "$_ud_n_add"
        printf '# impacted_symbols: %s\n\n' "$_ud_impact_count"
        awk -F "$_ud_sep" '$1 == "IMP" { printf "- [%s] %s %s (%s reference(s))\n", toupper($2), $3, $4, $6 }' "$_ud_impacts"
    } > "$_ud_summary"

    {
        printf '# Blood Toolchain Upgrade Guide (%s -> %s)\n\n' "$_ud_vfrom" "$_ud_vto"
        printf '## Summary\n'
        printf -- '- Removed APIs: %s\n' "$_ud_n_rem"
        printf -- '- Changed APIs: %s\n' "$_ud_n_chg"
        printf -- '- Added APIs: %s\n' "$_ud_n_add"
        printf -- '- Impacted symbols in `%s`: %s\n\n' "$_ud_src" "$_ud_impact_count"
        printf '## Impacted Symbols\n'
        if [ "$_ud_impact_count" -eq 0 ]; then
            printf 'No impacted symbols found in source tree.\n\n'
        else
            awk -F "$_ud_sep" '
                $1 == "IMP" {
                    if (started) printf "\n"
                    started = 1
                    printf "### `%s` (%s `%s`)\n", $4, $2, $3
                    printf "- Upstream signature: `%s`\n", $5
                }
                $1 == "HIT" {
                    printf "- `%s:%s`: `%s`\n", $2, $3, $4
                }
                END { if (started) printf "\n" }
            ' "$_ud_impacts"
        fi
        printf '## Migration Checklist\n'
        printf -- '- [ ] Run automated syntax/API rewrites: `blood rewrite --pass upgrade-%s-to-%s`\n' "$_ud_vfrom" "$_ud_vto"
        printf -- '- [ ] Update workspace dependencies: `blood pkg update`\n'
        printf -- '- [ ] Run `blood check --db <isolated_db>`, `blood lint --db <isolated_db>`, and `blood test --db <isolated_db>`\n'
        printf -- '- [ ] Re-run `bootstrap_blood.sh hazard-scan` and update `toolchain.lock.json` + `SHA256SUMS.txt`\n'
    } > "$_ud_guide"

    _ud_impacts_json=$(LC_ALL=C awk -F "$_ud_sep" '
        BEGIN {
            for (i = 1; i < 32; i++) {
                ch = sprintf("%c", i)
                if (i == 8) esc[ch] = "\\b"
                else if (i == 9) esc[ch] = "\\t"
                else if (i == 10) esc[ch] = "\\n"
                else if (i == 12) esc[ch] = "\\f"
                else if (i == 13) esc[ch] = "\\r"
                else esc[ch] = sprintf("\\u%04x", i)
            }
            esc["\\"] = "\\\\"
            esc["\""] = "\\\""
            printf "["
            imp_open = 0
            hit_cnt = 0
        }
        function je(s,   out, i, n, c) {
            out = ""
            n = length(s)
            for (i = 1; i <= n; i++) {
                c = substr(s, i, 1)
                if (c in esc) out = out esc[c]
                else out = out c
            }
            return out
        }
        $1 == "IMP" {
            if (imp_open) printf "]},"
            printf "{\"change\": \"%s\", \"kind\": \"%s\", \"symbol\": \"%s\", \"signature\": \"%s\", \"hits\": [", je($2), je($3), je($4), je($5)
            imp_open = 1
            hit_cnt = 0
        }
        $1 == "HIT" {
            if (hit_cnt > 0) printf ","
            printf "{\"file\": \"%s\", \"line\": %d, \"snippet\": \"%s\"}", je($2), $3 + 0, je($4)
            hit_cnt++
        }
        END {
            if (imp_open) printf "]}"
            printf "]"
        }
    ' "$_ud_impacts")

    _ud_extra=$(printf ',\n  "from_version": "%s",\n  "to_version": "%s",\n  "impacted_count": %s,\n  "impacts": %s,\n  "summary_file": "%s",\n  "upgrade_guide": "%s"' \
        "$(json_escape "$_ud_vfrom")" "$(json_escape "$_ud_vto")" "$_ud_impact_count" "$_ud_impacts_json" \
        "$(json_escape "$_ud_summary")" "$(json_escape "$_ud_guide")")
    emit_simple "upgrade-diff" "true" "Generated upgrade diff and guide in $_ud_out_abs" "$_ud_as_json" "$_ud_extra"
    return 0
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
  upgrade-diff    Analyze upstream api-diff.txt and generate UPGRADE.md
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

# Pre-scan for --json so any CLI usage error emits structured JSON when requested
OPT_JSON="0"
for _arg in "$@"; do
    if [ "$_arg" = "--json" ]; then
        OPT_JSON="1"
        break
    fi
done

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
OPT_DIFF_FILE=""
OPT_SOURCE_ROOT="fractalpus-native"
OPT_OUT_DIR=""
OPT_FROM_VER=""
OPT_TO_VER=""
OPT_DRY_RUN="0"
OPT_VERIFY_ONLY="0"
OPT_PRINT_ENV="0"
OPT_PREFLIGHT="0"
OPT_GH_ENV="0"
OPT_SKIP_VER="0"
OPT_EXTRA_TARGETS=""

append_extra_target() {
    if [ -z "$OPT_EXTRA_TARGETS" ]; then
        OPT_EXTRA_TARGETS=$(mktemp "${TMPDIR:-/tmp}/blood-extra-targets-XXXXXX")
    fi
    printf '%s\n' "$1" >> "$OPT_EXTRA_TARGETS"
}

cleanup_main_tmp() {
    _cm_rc=$?
    if [ -n "${OPT_EXTRA_TARGETS:-}" ] && [ -f "$OPT_EXTRA_TARGETS" ]; then
        rm -f "$OPT_EXTRA_TARGETS" || true
    fi
    return "$_cm_rc"
}
_cm_on_int() { exit 130; }
_cm_on_term() { exit 143; }
_cm_on_hup() { exit 129; }
trap cleanup_main_tmp EXIT
trap _cm_on_int INT
trap _cm_on_term TERM
trap _cm_on_hup HUP

is_known_flag() {
    case "$1" in
        --help|-h|--json|--dry-run|--verify-only|--print-env|--preflight|--github-env|--skip-version-check|\
        --archive|--platform|--dest|--install-dir|--lockfile|--checksums|--cache-dir|--blood-bin|\
        --workspace|--db-dir|--worker-slot|--isolated-db|--max-gb|--root|--workflow|--scripts|\
        --diff-file|--source-root|--out-dir|--from-version|--to-version)
            return 0 ;;
        *) return 1 ;;
    esac
}

require_opt_val() {
    _rov_flag="$1"
    _rov_argc="$2"
    _rov_val="${3:-}"
    if [ "$_rov_argc" -lt 2 ]; then
        fail_usage "bootstrap_blood" "Missing value for $_rov_flag" "$OPT_JSON"
    fi
    case "$_rov_val" in
        -*) fail_usage "bootstrap_blood" "Missing value for $_rov_flag (got option-like token '$_rov_val')" "$OPT_JSON" ;;
    esac
}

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
        --archive)
            require_opt_val "$1" "$#" "${2:-}"
            shift; OPT_ARCHIVE="$1"
            ;;
        --platform)
            require_opt_val "$1" "$#" "${2:-}"
            shift; OPT_PLATFORM="$1"
            ;;
        --dest|--install-dir)
            require_opt_val "$1" "$#" "${2:-}"
            shift; OPT_DEST="$1"
            ;;
        --lockfile)
            require_opt_val "$1" "$#" "${2:-}"
            shift; OPT_LOCKFILE="$1"
            ;;
        --checksums)
            require_opt_val "$1" "$#" "${2:-}"
            shift; OPT_CHECKSUMS="$1"
            ;;
        --cache-dir)
            require_opt_val "$1" "$#" "${2:-}"
            shift; OPT_CACHE_DIR="$1"
            ;;
        --blood-bin)
            require_opt_val "$1" "$#" "${2:-}"
            shift; OPT_BLOOD_BIN="$1"
            ;;
        --workspace)
            require_opt_val "$1" "$#" "${2:-}"
            shift; OPT_WORKSPACE="$1"
            ;;
        --db-dir)
            require_opt_val "$1" "$#" "${2:-}"
            shift; OPT_DB_DIR="$1"
            ;;
        --worker-slot|--isolated-db)
            require_opt_val "$1" "$#" "${2:-}"
            shift; OPT_WORKER_SLOT="$1"
            ;;
        --max-gb)
            require_opt_val "$1" "$#" "${2:-}"
            shift; OPT_MAX_GB="$1"
            ;;
        --root)
            require_opt_val "$1" "$#" "${2:-}"
            shift; OPT_ROOT="$1"
            ;;
        --workflow|--scripts)
            require_opt_val "$1" "$#" "${2:-}"
            shift; append_extra_target "$1"
            ;;
        --diff-file)
            require_opt_val "$1" "$#" "${2:-}"
            shift; OPT_DIFF_FILE="$1"
            ;;
        --source-root)
            require_opt_val "$1" "$#" "${2:-}"
            shift; OPT_SOURCE_ROOT="$1"
            ;;
        --out-dir)
            require_opt_val "$1" "$#" "${2:-}"
            shift; OPT_OUT_DIR="$1"
            ;;
        --from-version)
            require_opt_val "$1" "$#" "${2:-}"
            shift; OPT_FROM_VER="$1"
            ;;
        --to-version)
            require_opt_val "$1" "$#" "${2:-}"
            shift; OPT_TO_VER="$1"
            ;;
        *)
            fail_usage "bootstrap_blood" "Unknown argument: $1" "$OPT_JSON"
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
        fail_usage "bootstrap_blood" "Missing subcommand" "$OPT_JSON"
    fi
fi

case "$SUBCMD" in
    verify-archive)
        [ -n "$OPT_ARCHIVE" ] || fail_usage "verify-archive" "--archive is required" "$OPT_JSON"
        verify_archive_cmd "$OPT_ARCHIVE" "$OPT_PLATFORM" "$OPT_LOCKFILE" "$OPT_CHECKSUMS" "$OPT_JSON"
        ;;
    install)
        if [ -z "$OPT_DEST" ] && [ "$OPT_VERIFY_ONLY" != "1" ]; then
            fail_usage "install" "--dest (or --install-dir) is required" "$OPT_JSON"
        fi
        if [ "$OPT_VERIFY_ONLY" = "1" ] && [ -z "$OPT_DEST" ] && [ -z "$OPT_ARCHIVE" ]; then
            fail_usage "install" "--dest or --archive is required with --verify-only" "$OPT_JSON"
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
        hazard_scan_cmd "$OPT_ROOT" "$OPT_EXTRA_TARGETS" "$OPT_JSON"
        ;;
    upgrade-diff)
        [ -n "$OPT_DIFF_FILE" ] || fail_usage "upgrade-diff" "--diff-file is required" "$OPT_JSON"
        [ -n "$OPT_OUT_DIR" ] || fail_usage "upgrade-diff" "--out-dir is required" "$OPT_JSON"
        upgrade_diff_cmd "$OPT_DIFF_FILE" "$OPT_SOURCE_ROOT" "$OPT_OUT_DIR" "$OPT_FROM_VER" "$OPT_TO_VER" "$OPT_JSON"
        ;;
    isolated-db)
        [ -n "$OPT_WORKER_SLOT" ] || fail_usage "isolated-db" "--worker-slot is required" "$OPT_JSON"
        _db=$(resolve_isolated_db "$OPT_WORKER_SLOT" "$OPT_DB_DIR") || {
            emit_simple "isolated-db" "false" "Unsafe worker_slot: $OPT_WORKER_SLOT" "$OPT_JSON"
            exit 1
        }
        _extra=$(printf ',\n  "worker_slot": "%s",\n  "blood_db": "%s"' "$(json_escape "$OPT_WORKER_SLOT")" "$(json_escape "$_db")")
        emit_simple "isolated-db" "true" "$_db" "$OPT_JSON" "$_extra"
        ;;
    *)
        fail_usage "bootstrap_blood" "Unknown subcommand: $SUBCMD" "$OPT_JSON"
        ;;
esac
