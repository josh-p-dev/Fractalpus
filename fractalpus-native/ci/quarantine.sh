#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

# Static quarantine and hazard scanner for fractalpus-native.
# Enforces tightened exact-root exemptions, token/string-aware hazard scanning,
# depth-aware package.blood manifest checks, forbidden blood-command guard,
# and a built-in negative fixture self-test.
# Compatible with macOS Bash 3.2.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

SKIP_SELF_TEST=0
SELF_TEST_ONLY=0
for arg in "$@"; do
  case "${arg}" in
    --skip-self-test) SKIP_SELF_TEST=1 ;;
    --self-test-only) SELF_TEST_ONLY=1 ;;
    *)
      echo "ERROR: Unknown argument: ${arg}" >&2
      echo "Usage: $0 [--skip-self-test] [--self-test-only]" >&2
      exit 2
      ;;
  esac
done

# Build forbidden word dynamically so this script does not self-match.
DOC_SUB="doc""tor"

is_neg_compile_rel() {
  local rel="$1"
  case "${rel}" in
    hooks/neg_compile_test/*|\
    mcp/negative_compile/*|\
    memory/neg_compile_test/*|\
    octopus_brain/neg_compile_test/*|\
    quality_gates/neg_compile_test/*|\
    smartscripts/neg_compile_test/*)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

is_sys_ffi_rel() {
  local rel="$1"
  case "${rel}" in
    sys_ffi/*) return 0 ;;
    *) return 1 ;;
  esac
}

scan_blood_files() {
  local scan_root="$1"
  shift
  [ "$#" -gt 0 ] || return 0

  awk -v scan_root="${scan_root}" '
  function strip_line(raw,    n, i, c, c2, in_str, esc, out) {
    n = length(raw)
    in_str = 0
    esc = 0
    out = ""
    for (i = 1; i <= n; i++) {
      c = substr(raw, i, 1)
      if (in_str) {
        if (esc) {
          esc = 0
        } else if (c == "\\") {
          esc = 1
        } else if (c == "\"") {
          in_str = 0
          out = out "\""
        }
        continue
      }
      if (c == "/" && i < n) {
        c2 = substr(raw, i + 1, 1)
        if (c2 == "/") {
          break
        }
      }
      if (c == "\"") {
        in_str = 1
        out = out "\""
        continue
      }
      out = out c
    }
    return out
  }

  function extract_comment(raw,    n, i, c, c2, in_str, esc) {
    n = length(raw)
    in_str = 0
    esc = 0
    for (i = 1; i <= n; i++) {
      c = substr(raw, i, 1)
      if (in_str) {
        if (esc) {
          esc = 0
        } else if (c == "\\") {
          esc = 1
        } else if (c == "\"") {
          in_str = 0
        }
        continue
      }
      if (c == "/" && i < n) {
        c2 = substr(raw, i + 1, 1)
        if (c2 == "/") {
          return substr(raw, i)
        }
      }
      if (c == "\"") {
        in_str = 1
      }
    }
    return ""
  }

  # Unified comment-aware grammar: only real // line comments outside string literals
  function has_hazard_allow(comment) {
    if (comment == "") return 0
    if (comment ~ /^\/\/[ \t]*blood-hazard-allow:[ \t]*unseeded-map[ \t]*:[ \t]*[^[:space:]]/) return 1
    return 0
  }

  BEGIN {
    violations = 0
    prefix = scan_root "/"
    prefix_len = length(prefix)
  }
  FNR == 1 {
    prev_comment = ""
    rel = FILENAME
    if (substr(rel, 1, prefix_len) == prefix) {
      rel = substr(rel, prefix_len + 1)
    }
    allow_unsafe = (rel ~ /^sys_ffi\//) ? 1 : 0
  }
  {
    raw = $0
    sub(/\r$/, "", raw)
    code = strip_line(raw)
    comment = extract_comment(raw)

    # 1. std.Unsafe allowed ONLY under exact root sys_ffi/*
    if (allow_unsafe == 0 && code ~ /(^|[^A-Za-z0-9_])std\.Unsafe([^A-Za-z0-9_]|$)/) {
      printf "VIOLATION [std.Unsafe outside sys_ffi/] %s:%d: %s\n", rel, FNR, raw
      violations++
    }

    # 2. Unseeded std.(Map|Set|OrderedMap) unless same or previous line allows with reason
    if (code ~ /(^|[^A-Za-z0-9_])std\.(Map|Set|OrderedMap)([^A-Za-z0-9_]|$)/) {
      if (!has_hazard_allow(comment) && !has_hazard_allow(prev_comment)) {
        printf "VIOLATION [unseeded-map] %s:%d: %s\n", rel, FNR, raw
        violations++
      }
    }

    # 3. Unaudited crypto imports
    crypto_chk = code
    gsub(/(^|[^A-Za-z0-9_])std\.crypto\.SipKey([^A-Za-z0-9_]|$)/, " ", crypto_chk)
    if (crypto_chk ~ /(^|[^A-Za-z0-9_])std\.crypto([^A-Za-z0-9_]|$)/) {
      printf "VIOLATION [unaudited-crypto std.crypto] %s:%d: %s\n", rel, FNR, raw
      violations++
    }
    if (code ~ /(^|[^A-Za-z0-9_])std\.hash\.blake3([^A-Za-z0-9_]|$)/) {
      printf "VIOLATION [unaudited-crypto blake3] %s:%d: %s\n", rel, FNR, raw
      violations++
    }
    if (code ~ /(^|[^A-Za-z0-9_])pkg\/(http\/tls|tls|merkle|jwt|bls|kzg|secp256k1)([^A-Za-z0-9_]|$)/) {
      printf "VIOLATION [unaudited-crypto pkg] %s:%d: %s\n", rel, FNR, raw
      violations++
    }

    prev_comment = comment
  }
  END {
    exit (violations > 0 ? 1 : 0)
  }
  ' "$@"
}

scan_manifest_file() {
  local file="$1"
  local rel="$2"
  local is_kernel=0
  if [ "${rel}" = "kernel/package.blood" ]; then
    is_kernel=1
  fi

  awk -v rel="${rel}" -v is_kernel="${is_kernel}" '
  function strip_line_keep_quotes(raw,    n, i, c, c2, in_str, esc, out) {
    n = length(raw)
    in_str = 0
    esc = 0
    out = ""
    for (i = 1; i <= n; i++) {
      c = substr(raw, i, 1)
      if (in_str) {
        out = out c
        if (esc) {
          esc = 0
        } else if (c == "\\") {
          esc = 1
        } else if (c == "\"") {
          in_str = 0
        }
        continue
      }
      if (c == "/" && i < n) {
        c2 = substr(raw, i + 1, 1)
        if (c2 == "/") {
          break
        }
      }
      if (c == "\"") {
        in_str = 1
      }
      out = out c
    }
    return out
  }

  BEGIN {
    buf = ""
    violations = 0
  }
  {
    raw = $0
    sub(/\r$/, "", raw)
    cleaned = strip_line_keep_quotes(raw)
    buf = buf cleaned "\n"
  }
  END {
    # Walk buffer tracking strings, brace depth, Package { ... }, and Dep { ... } blocks.
    n = length(buf)
    in_str = 0
    esc = 0
    depth = 0
    pkg_depth = -1
    saw_kernel_caps = 0
    dep_sp = 0
    # Track pending keyword before "{"
    word = ""
    last_word = ""
    str_val = ""
    after_colon_in_field = ""
    # Tokenize into simple pass scanning chars
    in_name_expect_str = 0
    in_caps_expect_bracket = 0
    in_caps_bracket = 0
    caps_content = ""
    caps_owner_pkg_d1 = 0
    dep_name_d1 = 0

    for (i = 1; i <= n; i++) {
      c = substr(buf, i, 1)
      if (in_str) {
        if (esc) {
          str_val = str_val c
          esc = 0
        } else if (c == "\\") {
          esc = 1
        } else if (c == "\"") {
          in_str = 0
          if (dep_name_d1) {
            if (str_val ~ /^(bls|jwt|kzg|merkle|secp256k1|tls)$/) {
              printf "VIOLATION [banned-crypto-dep] %s: Dep name \"%s\" is forbidden\n", rel, str_val
              violations++
            }
            dep_name_d1 = 0
          }
          str_val = ""
        } else {
          str_val = str_val c
        }
        continue
      }

      if (c == "\"") {
        in_str = 1
        str_val = ""
        continue
      }

      if (in_caps_bracket) {
        if (c == "]") {
          in_caps_bracket = 0
          if (caps_owner_pkg_d1) {
            trimmed = caps_content
            gsub(/[ \t\r\n,]/, "", trimmed)
            if (trimmed != "") {
              printf "VIOLATION [kernel-caps-nonempty] %s: top-level Package caps must be [] (found [%s])\n", rel, caps_content
              violations++
            }
            caps_owner_pkg_d1 = 0
          }
          caps_content = ""
        } else {
          caps_content = caps_content c
        }
        continue
      }

      if (in_caps_expect_bracket) {
        if (c ~ /[ \t\r\n]/) {
          continue
        }
        if (c == "[") {
          in_caps_expect_bracket = 0
          in_caps_bracket = 1
          caps_content = ""
          continue
        } else {
          if (caps_owner_pkg_d1) {
            printf "VIOLATION [kernel-caps-malformed] %s: top-level Package caps must be []\n", rel
            violations++
            caps_owner_pkg_d1 = 0
          }
          in_caps_expect_bracket = 0
        }
      }

      if (in_name_expect_str) {
        if (c ~ /[ \t\r\n]/) {
          continue
        }
        # Next non-space is not a quote -> clear
        in_name_expect_str = 0
        dep_name_d1 = 0
      }

      if (c ~ /[A-Za-z0-9_]/) {
        word = word c
        continue
      }

      if (word != "") {
        last_word = word
        word = ""
      }

      if (c == ":") {
        if (dep_sp > 0 && depth == dep_stack[dep_sp] && last_word == "name") {
          dep_name_d1 = 1
          in_name_expect_str = 1
        }
        if (is_kernel && pkg_depth > 0 && depth == pkg_depth && last_word == "caps") {
          saw_kernel_caps = 1
          caps_owner_pkg_d1 = 1
          in_caps_expect_bracket = 1
        }
        last_word = ""
        continue
      }

      if (c == "{") {
        depth++
        if (is_kernel && pkg_depth == -1 && last_word == "Package") {
          pkg_depth = depth
        }
        if (last_word == "Dep") {
          dep_sp++
          dep_stack[dep_sp] = depth
        }
        last_word = ""
        continue
      }

      if (c == "}") {
        if (dep_sp > 0 && depth == dep_stack[dep_sp]) {
          dep_sp--
        }
        if (is_kernel && pkg_depth == depth) {
          pkg_depth = -1
        }
        depth--
        last_word = ""
        continue
      }
    }

    if (is_kernel && !saw_kernel_caps) {
      printf "VIOLATION [kernel-caps-missing] %s: missing top-level Package caps: []\n", rel
      violations++
    }

    exit (violations > 0 ? 1 : 0)
  }
  ' "${file}"
}

scan_forbidden_doctor_files() {
  local base_root="$1"
  shift
  [ "$#" -gt 0 ] || return 0

  awk -v base_root="${base_root}" -v doc_sub="${DOC_SUB}" '
  function strip_hash_comment(raw,    n, i, c, in_s, in_d, esc, out) {
    n = length(raw)
    in_s = 0; in_d = 0; esc = 0; out = ""
    for (i = 1; i <= n; i++) {
      c = substr(raw, i, 1)
      if (in_s) {
        out = out c
        if (c == "\047") in_s = 0
        continue
      }
      if (in_d) {
        out = out c
        if (esc) { esc = 0 }
        else if (c == "\\") { esc = 1 }
        else if (c == "\"") { in_d = 0 }
        continue
      }
      if (c == "\047") { in_s = 1; out = out c; continue }
      if (c == "\"") { in_d = 1; out = out c; continue }
      if (c == "#") break
      out = out c
    }
    return out
  }

  function check_balanced_lists(text, doc_sub,    i, n, c, esc, in_s, in_d, slice, pat_list, start_idx, depth, stack_ch, stack_pos) {
    n = length(text)
    in_s = 0; in_d = 0; esc = 0; depth = 0
    pat_list = "blood.*,.*[\"\047]" doc_sub "[\"\047]"
    for (i = 1; i <= n; i++) {
      c = substr(text, i, 1)
      if (in_s) {
        if (esc) { esc = 0 }
        else if (c == "\\") { esc = 1 }
        else if (c == "\047") { in_s = 0 }
        continue
      }
      if (in_d) {
        if (esc) { esc = 0 }
        else if (c == "\\") { esc = 1 }
        else if (c == "\"") { in_d = 0 }
        continue
      }
      if (c == "\047") { in_s = 1; continue }
      if (c == "\"") { in_d = 1; continue }
      if (c == "(" || c == "[") {
        depth++
        stack_ch[depth] = c
        stack_pos[depth] = i
        continue
      }
      if ((c == ")" && depth > 0 && stack_ch[depth] == "(") || (c == "]" && depth > 0 && stack_ch[depth] == "[")) {
        start_idx = stack_pos[depth]
        slice = substr(text, start_idx, i - start_idx + 1)
        depth--
        if (slice ~ /blood/ && slice ~ /,/ && slice ~ pat_list) {
          open_depth = 0
          return 1
        }
      }
    }
    open_depth = depth
    return 0
  }

  BEGIN {
    pat_cmd = "(^|[^a-z0-9_])blood(\\.exe)?[\"\047]?[ \t]+[\"\047]?" doc_sub "[\"\047]?([^a-z0-9_]|$)"
    pat_var = "[\"\047]?\\$(env:)?\\{?[a-z0-9_]*blood[a-z0-9_]*\\}?[\"\047]?[ \t]+[\"\047]?" doc_sub "[\"\047]?([^a-z0-9_]|$)"
    pat_gha = "[\"\047]?\\$\\{\\{[ \t]*env\\.(fp_)?blood_bin[ \t]*\\}\\}[\"\047]?[ \t]+[\"\047]?" doc_sub "[\"\047]?([^a-z0-9_]|$)"
    violations = 0
    prefix = base_root "/"
    prefix_len = length(prefix)
  }
  FNR == 1 {
    rel = FILENAME
    if (substr(rel, 1, prefix_len) == prefix) {
      rel = substr(rel, prefix_len + 1)
    }
    open_depth = 0
    buf = ""
    buf_lines = 0
  }
  {
    raw = $0
    sub(/\r$/, "", raw)
    # Ignore comment lines
    if (raw ~ /^[ \t]*#/) next
    if (raw ~ /^[ \t]*\/\//) next
    code = strip_hash_comment(raw)
    if (code ~ /^[ \t]*$/) next
    # Retain open balanced argument lists across lines (bounded to avoid O(N^3) blowup).
    line_low = tolower(code)
    if (open_depth > 0) {
      buf = buf " " line_low
      buf_lines++
    } else {
      buf = line_low
      buf_lines = 1
    }
    open_depth = 0
    hit_list = check_balanced_lists(buf, doc_sub)
    if (line_low ~ pat_cmd || line_low ~ pat_var || line_low ~ pat_gha || hit_list) {
      printf "VIOLATION [forbidden-blood-cmd] %s:%d: %s\n", rel, FNR, raw
      violations++
      open_depth = 0
      buf = ""
      buf_lines = 0
    } else if (open_depth == 0 || buf_lines >= 24 || length(buf) >= 4096) {
      open_depth = 0
      buf = ""
      buf_lines = 0
    }
  }
  END {
    exit (violations > 0 ? 1 : 0)
  }
  ' "$@"
}

run_scan() {
  local scan_root="$1"
  local is_selftest="$2"
  local total_failures=0
  local tmp_list
  tmp_list="$(mktemp "${RUNNER_TEMP:-/tmp}/fp-q-list-XXXXXX")"

  if [ ! -d "${scan_root}" ]; then
    rm -f "${tmp_list}"
    echo "ERROR: scan root does not exist: ${scan_root}" >&2
    return 1
  fi

  # 1. Scan all .blood files (source hazards + package.blood manifests).
  if ! find "${scan_root}" -type f -name '*.blood' | LC_ALL=C sort > "${tmp_list}"; then
    rm -f "${tmp_list}"
    echo "ERROR: find failed while enumerating .blood files in ${scan_root}" >&2
    return 1
  fi

  local blood_files=()
  while IFS= read -r abs_file; do
    [ -n "${abs_file}" ] || continue
    local rel="${abs_file#"${scan_root}"/}"

    case "${abs_file}" in
      */package.blood)
        if ! scan_manifest_file "${abs_file}" "${rel}"; then
          total_failures=$(( total_failures + 1 ))
        fi
        continue
        ;;
      */workspace.blood)
        continue
        ;;
    esac

    if is_neg_compile_rel "${rel}"; then
      continue
    fi

    blood_files+=("${abs_file}")
  done < "${tmp_list}"

  if [ "${#blood_files[@]}" -gt 0 ]; then
    if ! scan_blood_files "${scan_root}" "${blood_files[@]}"; then
      total_failures=$(( total_failures + 1 ))
    fi
  fi

  # 2. Scan scripts for forbidden blood command invocations (batched).
  if ! find "${scan_root}" -type f \( -name '*.py' -o -name '*.sh' -o -name '*.ps1' -o -name '*.yml' -o -name '*.yaml' \) | LC_ALL=C sort > "${tmp_list}"; then
    rm -f "${tmp_list}"
    echo "ERROR: find failed while enumerating script files in ${scan_root}" >&2
    return 1
  fi

  local script_files=()
  while IFS= read -r abs_file; do
    [ -n "${abs_file}" ] || continue
    local rel="${abs_file#"${scan_root}"/}"
    case "${rel}" in
      toolchain/bootstrap_blood.py|ci/quarantine.sh|ci/quarantine.ps1)
        continue
        ;;
    esac
    script_files+=("${abs_file}")
  done < "${tmp_list}"

  if [ "${#script_files[@]}" -gt 0 ]; then
    if ! scan_forbidden_doctor_files "${scan_root}" "${script_files[@]}"; then
      total_failures=$(( total_failures + 1 ))
    fi
  fi

  # 3. Also scan .github/workflows/*.yml when scanning the real repo (batched).
  if [ "${is_selftest}" -eq 0 ] && [ -d "${REPO_ROOT}/.github/workflows" ]; then
    if ! find "${REPO_ROOT}/.github/workflows" -maxdepth 1 -type f \( -name '*.yml' -o -name '*.yaml' \) | LC_ALL=C sort > "${tmp_list}"; then
      rm -f "${tmp_list}"
      echo "ERROR: find failed while enumerating workflow files" >&2
      return 1
    fi
    local workflow_files=()
    while IFS= read -r abs_file; do
      [ -n "${abs_file}" ] || continue
      workflow_files+=("${abs_file}")
    done < "${tmp_list}"
    if [ "${#workflow_files[@]}" -gt 0 ]; then
      if ! scan_forbidden_doctor_files "${REPO_ROOT}" "${workflow_files[@]}"; then
        total_failures=$(( total_failures + 1 ))
      fi
    fi
  fi

  rm -f "${tmp_list}"
  [ "${total_failures}" -eq 0 ]
}

run_self_test() {
  local st_root
  st_root="$(mktemp -d "${RUNNER_TEMP:-/tmp}/fp-quarantine-selftest-XXXXXX")"
  trap 'rm -rf "${st_root}"' RETURN

  local failed=0

  # Fixture 1: std.Unsafe in nested fake foo/sys_ffi/bad.blood -> REJECT
  local f1="${st_root}/f1"
  mkdir -p "${f1}/foo/sys_ffi"
  printf 'fn bad() { std.Unsafe.noop() }\n' > "${f1}/foo/sys_ffi/bad.blood"
  if run_scan "${f1}" 1 >/dev/null 2>&1; then
    echo "SELF-TEST FAIL [1]: expected REJECT for std.Unsafe in foo/sys_ffi/bad.blood" >&2
    failed=1
  else
    echo "SELF-TEST PASS [1]: rejected std.Unsafe in foo/sys_ffi/bad.blood"
  fi

  # Fixture 2: Unseeded std.Map without blood-hazard-allow -> REJECT
  local f2="${st_root}/f2"
  mkdir -p "${f2}/pkg"
  printf 'fn bad() { let m = std.Map.new() }\n' > "${f2}/pkg/map.blood"
  if run_scan "${f2}" 1 >/dev/null 2>&1; then
    echo "SELF-TEST FAIL [2]: expected REJECT for unseeded std.Map" >&2
    failed=1
  else
    echo "SELF-TEST PASS [2]: rejected unseeded std.Map without allow comment"
  fi

  # Fixture 3: kernel/package.blood with top-level caps: [.Fs] and nested dep caps: [] -> REJECT
  local f3="${st_root}/f3"
  mkdir -p "${f3}/kernel"
  cat > "${f3}/kernel/package.blood" <<'EOF'
Package {
    name: "fractalpus_kernel"
    caps: [.Fs]
    deps: [
        Dep { name: "helper", source: .Path { path: "../helper" }, caps: [] }
    ]
}
EOF
  if run_scan "${f3}" 1 >/dev/null 2>&1; then
    echo "SELF-TEST FAIL [3]: expected REJECT for kernel/package.blood with caps: [.Fs]" >&2
    failed=1
  else
    echo "SELF-TEST PASS [3]: rejected kernel/package.blood with non-empty top-level caps"
  fi

  # Fixture 4: Dep { source: .Path { path: "../x" }, name: "tls" } -> REJECT
  local f4="${st_root}/f4"
  mkdir -p "${f4}/netpkg"
  cat > "${f4}/netpkg/package.blood" <<'EOF'
Package {
    name: "netpkg"
    caps: []
    deps: [
        Dep { source: .Path { path: "../x" }, name: "tls" }
    ]
}
EOF
  if run_scan "${f4}" 1 >/dev/null 2>&1; then
    echo "SELF-TEST FAIL [4]: expected REJECT for Dep name \"tls\"" >&2
    failed=1
  else
    echo "SELF-TEST PASS [4]: rejected banned crypto Dep name \"tls\""
  fi

  # Fixture 5: Forbidden blood command invocation forms in script fixtures -> REJECT ALL
  local f5_case f5_file f5_body f5_idx=0
  while IFS='|' read -r f5_file f5_body; do
    f5_idx=$(( f5_idx + 1 ))
    f5_case="${st_root}/f5_${f5_idx}"
    mkdir -p "${f5_case}/scripts"
    printf '%b\n' "${f5_body}" > "${f5_case}/scripts/${f5_file}"
    if run_scan "${f5_case}" 1 >/dev/null 2>&1; then
      echo "SELF-TEST FAIL [5.${f5_idx}]: expected REJECT for ${f5_file}: ${f5_body}" >&2
      failed=1
    else
      echo "SELF-TEST PASS [5.${f5_idx}]: rejected forbidden form in ${f5_file}"
    fi
  done <<EOF
a.sh|blood ${DOC_SUB} --check
b.ps1|blood.exe ${DOC_SUB} --check
c.sh|"\$BLOOD_BIN" ${DOC_SUB}
d.sh|"\${FP_BLOOD_BIN}" ${DOC_SUB}
e.yml|run: \${{ env.BLOOD_BIN }} ${DOC_SUB}
f.py|subprocess.run(["blood", "${DOC_SUB}"])
g.py|subprocess.run(('blood', '${DOC_SUB}'))
h.py|subprocess.run(["blood.exe", "${DOC_SUB}"])
i.py|subprocess.Popen([blood_bin, "${DOC_SUB}"])
j.py|subprocess.run([\n    "blood", # executable\n    "${DOC_SUB}",\n])
k.ps1|& "C:/Program Files/blood.exe" "${DOC_SUB}"
l.py|subprocess.run([str(blood_bin), "${DOC_SUB}"])
m.py|subprocess.run([os.environ["BLOOD_BIN"], "${DOC_SUB}"])
EOF

  # Fixture 6: Positive control (including valid comment-aware hazard-allow annotations) -> PASS
  local f6="${st_root}/f6"
  mkdir -p "${f6}/kernel" "${f6}/pkg"
  cat > "${f6}/kernel/package.blood" <<'EOF'
Package {
    name: "fractalpus_kernel"
    caps: []
    test_caps: [.Clock]
}
EOF
  cat > "${f6}/pkg/ok.blood" <<'EOF'
fn ok() -> Str {
    let s = "std.Unsafe std.Map std.crypto"
    // blood-hazard-allow: unseeded-map: audited
    let m1 = std.Map.new()
    let m2 = std.Map.new() // blood-hazard-allow: unseeded-map: audited
    let _k = std.crypto.SipKey.zero()
    return s
}
EOF
  if run_scan "${f6}" 1; then
    echo "SELF-TEST PASS [6]: positive control accepted"
  else
    echo "SELF-TEST FAIL [6]: expected PASS for positive control" >&2
    failed=1
  fi

  # Fixture 7: String-literal blood-hazard-allow spoof (prev line) -> REJECT
  local f7="${st_root}/f7"
  mkdir -p "${f7}/pkg"
  cat > "${f7}/pkg/spoof.blood" <<'EOF'
let s = "// blood-hazard-allow: unseeded-map: fake"
let m = std.Map.new()
EOF
  if run_scan "${f7}" 1 >/dev/null 2>&1; then
    echo "SELF-TEST FAIL [7]: expected REJECT for string-literal blood-hazard-allow spoof" >&2
    failed=1
  else
    echo "SELF-TEST PASS [7]: rejected string-literal blood-hazard-allow spoof"
  fi

  # Fixture 8: Inline string-literal spoof on same line -> REJECT
  local f8="${st_root}/f8"
  mkdir -p "${f8}/pkg"
  printf 'let s = "// blood-hazard-allow: unseeded-map: fake"; let m = std.Map.new()\n' > "${f8}/pkg/spoof_inline.blood"
  if run_scan "${f8}" 1 >/dev/null 2>&1; then
    echo "SELF-TEST FAIL [8]: expected REJECT for inline string-literal spoof" >&2
    failed=1
  else
    echo "SELF-TEST PASS [8]: rejected inline string-literal spoof"
  fi

  # Fixture 9: Empty reason in blood-hazard-allow comment -> REJECT
  local f9="${st_root}/f9"
  mkdir -p "${f9}/pkg"
  printf '// blood-hazard-allow: unseeded-map:   \nlet m = std.Map.new()\n' > "${f9}/pkg/empty_reason.blood"
  if run_scan "${f9}" 1 >/dev/null 2>&1; then
    echo "SELF-TEST FAIL [9]: expected REJECT for empty-reason blood-hazard-allow" >&2
    failed=1
  else
    echo "SELF-TEST PASS [9]: rejected empty-reason blood-hazard-allow"
  fi

  # Fixture 10: Form-feed-only reason in blood-hazard-allow comment -> REJECT
  local f10="${st_root}/f10"
  mkdir -p "${f10}/pkg"
  printf '// blood-hazard-allow: unseeded-map: \f\nlet m = std.Map.new()\n' > "${f10}/pkg/ff_reason.blood"
  if run_scan "${f10}" 1 >/dev/null 2>&1; then
    echo "SELF-TEST FAIL [10]: expected REJECT for form-feed-only blood-hazard-allow" >&2
    failed=1
  else
    echo "SELF-TEST PASS [10]: rejected form-feed-only blood-hazard-allow"
  fi

  rm -rf "${st_root}"
  trap - RETURN
  return "${failed}"
}

if [ "${SKIP_SELF_TEST}" -eq 0 ]; then
  echo "=== Running quarantine negative-fixture self-test ==="
  run_self_test
  echo "Quarantine self-test passed (22/22)."
fi

if [ "${SELF_TEST_ONLY}" -eq 1 ]; then
  exit 0
fi

RAW_SCAN_ROOT="${FP_BLOOD_SCAN_ROOT:-fractalpus-native}"
case "${RAW_SCAN_ROOT}" in
  /*|[A-Za-z]:/*|[A-Za-z]:\\*) SCAN_ROOT="${RAW_SCAN_ROOT}" ;;
  *) SCAN_ROOT="${REPO_ROOT}/${RAW_SCAN_ROOT}" ;;
esac

echo "=== Running quarantine scan on ${SCAN_ROOT} ==="
if run_scan "${SCAN_ROOT}" 0; then
  echo "Quarantine scan passed: 0 violations."
else
  echo "ERROR: Quarantine scan failed." >&2
  exit 1
fi
