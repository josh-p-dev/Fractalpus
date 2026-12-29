#!/usr/bin/env bash
# Pure POSIX shell + awk Blood CI quarantine scanner (zero external runtime deps).
set -eu

SKIP_SELF_TEST=0
SELF_TEST_ONLY=0

for arg in "$@"; do
  case "$arg" in
    --skip-self-test) SKIP_SELF_TEST=1 ;;
    --self-test-only) SELF_TEST_ONLY=1 ;;
    *)
      echo "Unknown argument: $arg" >&2
      exit 1
      ;;
  esac
done

if [ "$SKIP_SELF_TEST" -eq 1 ] && [ "$SELF_TEST_ONLY" -eq 1 ]; then
  echo "Cannot specify both --skip-self-test and --self-test-only" >&2
  exit 1
fi

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
REPO_ROOT="$(CDPATH= cd -- "$SCRIPT_DIR/../.." && pwd)"
NATIVE_ROOT="$REPO_ROOT/fractalpus-native"
WORKFLOWS_DIR="$REPO_ROOT/.github/workflows"

if [ -n "${FP_BLOOD_SCAN_ROOT:-}" ]; then
  case "$FP_BLOOD_SCAN_ROOT" in
    /*) SCAN_ROOT="$FP_BLOOD_SCAN_ROOT" ;;
    *)  SCAN_ROOT="$REPO_ROOT/$FP_BLOOD_SCAN_ROOT" ;;
  esac
else
  SCAN_ROOT="$NATIVE_ROOT"
fi

run_awk_scanner() {
  awk -v mode="$1" -v rel_arg="${2:-}" '
function is_word(c) {
  return (c ~ /[A-Za-z0-9_]/)
}

function has_word_lit(s, lit,    pos, before, after, rest, off) {
  rest = s
  off = 0
  while ((pos = index(rest, lit)) > 0) {
    before = (off + pos > 1) ? substr(s, off + pos - 1, 1) : ""
    after  = (off + pos + length(lit) <= length(s)) ? substr(s, off + pos + length(lit), 1) : ""
    if (!is_word(before) && !is_word(after)) return 1
    off += pos
    rest = substr(rest, pos + 1)
  }
  return 0
}

function mask_strings_and_split_comment(line,    i, n, c, out, in_str, esc) {
  n = length(line)
  out = ""
  in_str = 0
  esc = 0
  for (i = 1; i <= n; i++) {
    c = substr(line, i, 1)
    if (in_str) {
      if (esc) { esc = 0 }
      else if (c == "\\") { esc = 1 }
      else if (c == "\"") { in_str = 0; out = out "\"" }
    } else {
      if (c == "\"") {
        in_str = 1
        out = out "\""
      } else if (c == "/" && i < n && substr(line, i + 1, 1) == "/") {
        code_part = out
        comment_part = substr(line, i)
        return
      } else {
        out = out c
      }
    }
  }
  code_part = out
  comment_part = ""
}

function strip_sipkey(s,    pos, before, after, out, rest) {
  out = ""
  rest = s
  while ((pos = index(rest, "std.crypto.SipKey")) > 0) {
    before = (pos > 1) ? substr(rest, pos - 1, 1) : ""
    after = (pos + 17 <= length(rest)) ? substr(rest, pos + 17, 1) : ""
    if (!is_word(before) && !is_word(after)) {
      out = out substr(rest, 1, pos - 1) " "
      rest = substr(rest, pos + 17)
    } else {
      out = out substr(rest, 1, pos)
      rest = substr(rest, pos + 1)
    }
  }
  return out rest
}

function scan_source(rel, text,    nlines, i, line, allowed, prev, hits, c_no_sip, p_idx, pkgs, pk) {
  hits = 0
  prev = 0
  nlines = split(text, lines, "\n")
  split("http/tls tls merkle jwt bls kzg secp256k1", pkgs, " ")
  for (i = 1; i <= nlines; i++) {
    line = lines[i]
    if (index(line, "std.") == 0 && index(line, "pkg/") == 0 && index(line, "blood-hazard-allow:") == 0) {
      prev = 0
      continue
    }
    mask_strings_and_split_comment(line)
    allowed = (comment_part ~ /^\/\/[ \t]*blood-hazard-allow:[ \t]*unseeded-map[ \t]*:[ \t]*[^ \t\r\n\f\v]/) ? 1 : 0

    if (substr(rel, 1, 8) != "sys_ffi/" && has_word_lit(code_part, "std.Unsafe")) {
      emit("std.Unsafe outside sys_ffi/", rel, i); hits++
    }
    if (!allowed && !prev) {
      if (has_word_lit(code_part, "std.Map") || has_word_lit(code_part, "std.Set") || has_word_lit(code_part, "std.OrderedMap")) {
        emit("unseeded-map", rel, i); hits++
      }
    }
    c_no_sip = strip_sipkey(code_part)
    if (has_word_lit(c_no_sip, "std.crypto")) {
      emit("unaudited-crypto std.crypto", rel, i); hits++
    }
    if (has_word_lit(code_part, "std.hash.blake3")) {
      emit("unaudited-crypto blake3", rel, i); hits++
    }
    if (index(code_part, "pkg/") > 0) {
      for (p_idx in pkgs) {
        pk = "pkg/" pkgs[p_idx]
        if (has_word_lit(code_part, pk)) {
          emit("unaudited-crypto pkg", rel, i); hits++
          break
        }
      }
    }
    prev = allowed
  }
  return hits
}

function unescape_str(s,    i, n, c, out) {
  n = length(s)
  out = ""
  for (i = 1; i <= n; i++) {
    c = substr(s, i, 1)
    if (c == "\\" && i < n) {
      i++
      out = out substr(s, i, 1)
    } else {
      out = out c
    }
  }
  gsub(/^[ \t\r\n]+|[ \t\r\n]+$/, "", out)
  return out
}

function scan_manifest(rel, text,    kernel, ntok, i, n, c, j, tok, stack, sp, saw_caps, hits, val, top, pkg_cnt, k, inner, banned) {
  hits = 0
  kernel = (rel == "kernel/package.blood") ? 1 : 0
  banned["bls"]=1; banned["jwt"]=1; banned["kzg"]=1; banned["merkle"]=1; banned["secp256k1"]=1; banned["tls"]=1

  ntok = 0
  n = length(text)
  i = 1
  while (i <= n) {
    c = substr(text, i, 1)
    if (c ~ /[ \t\r\n]/) { i++; continue }
    if (c == "/" && i < n && substr(text, i + 1, 1) == "/") {
      while (i <= n && substr(text, i, 1) != "\n") i++
      continue
    }
    if (c == "\"") {
      j = i + 1
      while (j <= n) {
        if (substr(text, j, 1) == "\\") { j += 2; continue }
        if (substr(text, j, 1) == "\"") { j++; break }
        j++
      }
      tok[++ntok] = substr(text, i, j - i)
      i = j
      continue
    }
    if (is_word(c)) {
      j = i + 1
      while (j <= n && is_word(substr(text, j, 1))) j++
      tok[++ntok] = substr(text, i, j - i)
      i = j
      continue
    }
    tok[++ntok] = c
    i++
  }
  tok[ntok + 1] = ""; tok[ntok + 2] = ""; tok[ntok + 3] = ""

  sp = 0
  saw_caps = 0
  for (i = 1; i <= ntok; i++) {
    if (tok[i] == "{") {
      stack[++sp] = (i > 1) ? tok[i - 1] : ""
    } else if (tok[i] == "}" && sp > 0) {
      sp--
    } else if (sp > 0 && tok[i + 1] == ":") {
      val = tok[i + 2]
      top = stack[sp]
      if (top == "Dep" && tok[i] == "name" && substr(val, 1, 1) == "\"") {
        inner = unescape_str(substr(val, 2, length(val) - 2))
        if (inner in banned) {
          emit("banned-crypto-dep", rel, val); hits++
        }
      }
      if (kernel && top == "Package" && tok[i] == "caps") {
        pkg_cnt = 0
        for (k = 1; k <= sp; k++) if (stack[k] == "Package") pkg_cnt++
        if (pkg_cnt == 1) {
          saw_caps = 1
          if (val != "[") {
            emit("kernel-caps-malformed", rel, tok[i]); hits++
          } else if (tok[i + 3] != "]") {
            emit("kernel-caps-nonempty", rel, tok[i]); hits++
          }
        }
      }
    }
  }
  pkg_cnt = 0
  for (k = 1; k <= sp; k++) if (stack[k] == "Package") pkg_cnt++
  if (kernel && (!saw_caps || pkg_cnt > 0)) {
    emit("kernel-caps-missing", rel, "expected balanced Package with caps: []"); hits++
  }
  return hits
}

function strip_hash_comment(line,    i, n, c, q, esc) {
  n = length(line)
  q = ""
  esc = 0
  for (i = 1; i <= n; i++) {
    c = substr(line, i, 1)
    if (q != "") {
      if (esc) { esc = 0 }
      else if (q == "\"" && c == "\\") { esc = 1 }
      else if (c == q) { q = "" }
    } else {
      if (c == "\"" || c == "\047") { q = c }
      else if (c == "#") { return substr(line, 1, i - 1) }
    }
  }
  return line
}

function direct_cmd_hit(line, sub_cmd,    pat1, pat2, pat3) {
  pat1 = "(^|[^a-z0-9_])blood(\\.exe)?[\"\047]?[ \t]+[\"\047]?" sub_cmd "([^a-z0-9_]|$)"
  pat2 = "\\$(env:)?\\{?[a-z0-9_]*blood[a-z0-9_]*\\}?[\"\047]?[ \t]+[\"\047]?" sub_cmd "([^a-z0-9_]|$)"
  pat3 = "\\$\\{\\{[ \t]*env\\.(fp_)?blood_bin[ \t]*\\}\\}[\"\047]?[ \t]+[\"\047]?" sub_cmd "([^a-z0-9_]|$)"
  return (line ~ pat1 || line ~ pat2 || line ~ pat3)
}

function pos_gt(l1, p1, l2, p2) {
  if (l1 != l2) return (l1 > l2)
  return (p1 > p2)
}

function scan_commands(rel, text,    sub_cmd, lower, nlines, i, line, trimmed, hits, sp, st_ch, st_l, st_p, b_l, b_p, c_l, c_p, done_l, done_p, hit, q, esc, j, n, ch, sub_len) {
  hits = 0
  sub_cmd = "doc" "tor"
  sub_len = length(sub_cmd)
  lower = tolower(text)
  if (index(lower, sub_cmd) == 0 || index(lower, "blood") == 0) return 0

  sp = 0
  b_l = -1; b_p = -1; c_l = -1; c_p = -1; done_l = -1; done_p = -1
  nlines = split(lower, lines, "\n")
  for (i = 1; i <= nlines; i++) {
    line = lines[i]
    trimmed = line
    sub(/^[ \t]+/, "", trimmed)
    if (substr(trimmed, 1, 1) == "#" || substr(trimmed, 1, 2) == "//") continue
    line = strip_hash_comment(line)
    hit = direct_cmd_hit(line, sub_cmd)
    q = ""
    esc = -1
    n = length(line)
    for (j = 1; j <= n; j++) {
      ch = substr(line, j, 1)
      if (substr(line, j, 5) == "blood") {
        b_l = i; b_p = j
      } else if (ch == ",") {
        c_l = b_l; c_p = b_p
      }
      if ((ch == "\"" || ch == "\047") && substr(line, j + 1, sub_len) == sub_cmd && substr(line, j + 1 + sub_len, 1) ~ /^["\047]$/) {
        done_l = c_l; done_p = c_p
      }
      if (j == esc) { continue }
      else if (q != "") {
        if (ch == "\\") { esc = j + 1 }
        else if (ch == q) { q = "" }
      } else if (ch == "\"" || ch == "\047") {
        q = ch
      } else if (ch == "(" || ch == "[") {
        sp++
        st_ch[sp] = (ch == "(") ? ")" : "]"
        st_l[sp] = i; st_p[sp] = j
      } else if (sp > 0 && ch == st_ch[sp]) {
        if (pos_gt(done_l, done_p, st_l[sp], st_p[sp])) hit = 1
        sp--
      }
    }
    if (hit) {
      emit("forbidden-blood-cmd", rel, i); hits++
      sp = 0
    }
  }
  return hits
}

function is_negative(rel) {
  return (substr(rel, 1, 23) == "hooks/neg_compile_test/" ||
          substr(rel, 1, 21) == "mcp/negative_compile/" ||
          substr(rel, 1, 24) == "memory/neg_compile_test/" ||
          substr(rel, 1, 31) == "octopus_brain/neg_compile_test/" ||
          substr(rel, 1, 31) == "quality_gates/neg_compile_test/" ||
          substr(rel, 1, 30) == "smartscripts/neg_compile_test/")
}

function scan_text(rel, text,    name, lname, k) {
  k = split(rel, parts, "/")
  name = parts[k]
  lname = tolower(name)
  if (lname == "package.blood") return scan_manifest(rel, text)
  if (length(lname) >= 6 && substr(lname, length(lname) - 5) == ".blood") {
    if (name != "workspace.blood" && !is_negative(rel)) return scan_source(rel, text)
    return 0
  }
  if (rel != "toolchain/bootstrap_blood.py" && rel != "ci/quarantine.sh" && rel != "ci/quarantine.ps1") {
    return scan_commands(rel, text)
  }
  return 0
}

function emit(label, rel, loc) {
  if (!quiet) printf "VIOLATION [%s] %s:%s\n", label, rel, loc
}

BEGIN {
  if (mode == "selftest") {
    quiet = 1
    allow = "// blood-hazard-allow: unseeded-map: "
    sub_cmd = "doc" "tor"
    nc = 0
    c_rel[++nc] = "foo/sys_ffi/bad.blood"; c_body[nc] = "std.Unsafe"
    c_rel[++nc] = "map.blood";             c_body[nc] = "std.Map.new()"
    c_rel[++nc] = "kernel/package.blood";  c_body[nc] = "Package { caps: [.Fs] deps: [Dep { caps: [] }] }"
    c_rel[++nc] = "mod/package.blood";     c_body[nc] = "Dep { source: .Path { path: \"../x\" }, name: \"tls\" }"
    c_rel[++nc] = "spoof.blood";           c_body[nc] = "\"" allow "fake\"\nstd.Map"
    c_rel[++nc] = "inline.blood";          c_body[nc] = "\"" allow "fake\"; std.Map"
    c_rel[++nc] = "empty.blood";           c_body[nc] = allow "\nstd.Map"
    c_rel[++nc] = "ff.blood";              c_body[nc] = allow "\f\nstd.Map"

    t[1]  = "blood @ --check"
    t[2]  = "blood.exe @ --check"
    t[3]  = "\"$BLOOD_BIN\" @"
    t[4]  = "\"${FP_BLOOD_BIN}\" @"
    t[5]  = "run: ${{ env.BLOOD_BIN }} @"
    t[6]  = "subprocess.run([\"blood\", \"@\"])"
    t[7]  = "subprocess.run((\047blood\047, \047@\047))"
    t[8]  = "subprocess.run([\"blood.exe\", \"@\"])"
    t[9]  = "subprocess.Popen([blood_bin, \"@\"])"
    t[10] = "subprocess.run([\n    \"blood\", # executable\n    \"@\",\n])"
    t[11] = "& \"C:/Program Files/blood.exe\" \"@\""
    t[12] = "subprocess.run([str(blood_bin), \"@\"])"
    t[13] = "subprocess.run([os.environ[\"BLOOD_BIN\"], \"@\"])"
    for (i = 1; i <= 13; i++) {
      gsub(/@/, sub_cmd, t[i])
      c_rel[++nc] = "fixture.py"; c_body[nc] = t[i]
    }
    for (i = 1; i <= nc; i++) {
      if (scan_text(c_rel[i], c_body[i]) == 0) {
        printf "SELF-TEST FAIL: %s accepted %s\n", c_rel[i], c_body[i] > "/dev/stderr"
        exit 1
      }
    }
    good = "\"std.Unsafe std.Map std.crypto\"\n// std.Unsafe\n" allow "ok\nstd.Map\nstd.Map " allow "ok"
    if (scan_text("ok.blood", good) > 0 || scan_text("kernel/package.blood", "Package { caps: [] test_caps: [.Clock] }") > 0) {
      print "SELF-TEST FAIL: rejected positive control" > "/dev/stderr"
      exit 1
    }
    printf "Quarantine self-test passed (%d/%d).\n", nc + 1, nc + 1
    exit 0
  }
  quiet = 0
  buf = ""
}
{
  if (NR == 1) sub(/^\357\273\277/, "", $0)
  buf = (NR == 1) ? $0 : (buf "\n" $0)
}
END {
  if (mode == "scan") {
    if (scan_text(rel_arg, buf) > 0) exit 1
    exit 0
  }
}
' "${3:-/dev/null}"
}

if [ "$SKIP_SELF_TEST" -eq 0 ]; then
  run_awk_scanner selftest
fi

if [ "$SELF_TEST_ONLY" -eq 1 ]; then
  exit 0
fi

if [ ! -d "$SCAN_ROOT" ]; then
  echo "ERROR: scan root does not exist: $SCAN_ROOT" >&2
  exit 1
fi

FAILED=0

scan_file() {
  local rel="$1"
  local full="$2"
  case "$rel" in
    toolchain/bootstrap_blood.py|ci/quarantine.sh|ci/quarantine.ps1) return 0 ;;
  esac
  if [ -L "$full" ] || [ ! -f "$full" ]; then
    return 0
  fi
  if ! run_awk_scanner scan "$rel" "$full"; then
    FAILED=1
  fi
}

while IFS= read -r full; do
  [ -n "$full" ] || continue
  rel="${full#"$SCAN_ROOT"/}"
  scan_file "$rel" "$full"
done < <(find "$SCAN_ROOT" -type f \( -name '*.blood' -o -name '*.py' -o -name '*.ps1' -o -name '*.sh' -o -name '*.yaml' -o -name '*.yml' \) | LC_ALL=C sort)

if [ -d "$WORKFLOWS_DIR" ]; then
  for wf in "$WORKFLOWS_DIR"/*.yaml "$WORKFLOWS_DIR"/*.yml; do
    [ -e "$wf" ] || continue
    rel="${wf#"$REPO_ROOT"/}"
    scan_file "$rel" "$wf"
  done
fi

if [ "$FAILED" -ne 0 ]; then
  exit 1
fi

echo "Quarantine scan passed: 0 violations."
exit 0
