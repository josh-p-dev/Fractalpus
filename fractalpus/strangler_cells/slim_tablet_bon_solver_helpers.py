"""Cohesive strangler-fig helpers extracted from ``slim_tablet_bon_solver.py``.

Pure Python 3.10+ stdlib only. Zero imports from ``slim_tablet_bon_solver.py``.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

_BOILERPLATE_LINE_RE = re.compile(
    r"^\s*(?:[-=_*#~]{4,}|\[(?:INFO|DEBUG|TRACE|VERBOSE|HEARTBEAT|BOOT)\].*|"
    r"timestamp=.*|session_id=.*|request_id=.*|trace_id=.*)\s*$",
    re.IGNORECASE,
)
_PADDING_PROSE_RE = re.compile(
    r"^\s*(?:lorem ipsum|note:\s*this is an archival|auto-generated log padding|"
    r"historical telemetry filler|superseded draft line|verbose runtime dump).*$",
    re.IGNORECASE,
)

_SAFE_EXEC_BUILTINS: dict[str, Any] = {
    "abs": abs,
    "all": all,
    "any": any,
    "bool": bool,
    "dict": dict,
    "enumerate": enumerate,
    "filter": filter,
    "float": float,
    "frozenset": frozenset,
    "int": int,
    "isinstance": isinstance,
    "len": len,
    "list": list,
    "map": map,
    "max": max,
    "min": min,
    "ord": ord,
    "chr": chr,
    "pow": pow,
    "range": range,
    "reversed": reversed,
    "round": round,
    "set": set,
    "sorted": sorted,
    "str": str,
    "sum": sum,
    "tuple": tuple,
    "type": type,
    "zip": zip,
    "ValueError": ValueError,
    "TypeError": TypeError,
    "KeyError": KeyError,
    "IndexError": IndexError,
    "ZeroDivisionError": ZeroDivisionError,
}

_FORBIDDEN_CODE_CALLS: frozenset[str] = frozenset(
    {"open", "eval", "exec", "__import__", "compile", "input"}
)
_FORBIDDEN_CODE_MODULES: frozenset[str] = frozenset(
    {"os", "sys", "subprocess", "socket", "shutil", "pathlib", "urllib", "http"}
)


def _clamp_unit(value: Any, default: float = 0.5) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    fval = float(value)
    if not math.isfinite(fval):
        return default
    return max(0.0, min(1.0, fval))


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _truncate_utf8_safe(text: str, max_bytes: int) -> tuple[str, bool]:
    """Truncate *text* so its UTF-8 encoding is at most *max_bytes* without splitting chars."""
    if max_bytes <= 0:
        return "", bool(text)
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    lo, hi = 0, len(text)
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if len(text[:mid].encode("utf-8")) <= max_bytes:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return text[:best], True


def _serialize_raw_tablet(raw_tablet: str | Mapping[str, Any]) -> str:
    if isinstance(raw_tablet, Mapping):
        return _canonical_json(raw_tablet)
    return str(raw_tablet) if raw_tablet is not None else ""


def _check_safe_python_ast(code: str) -> tuple[bool, str | None]:
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return False, f"SyntaxError: {exc}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".", 1)[0] in _FORBIDDEN_CODE_MODULES:
                    return False, f"forbidden_import:{alias.name}"
        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").split(".", 1)[0]
            if mod in _FORBIDDEN_CODE_MODULES:
                return False, f"forbidden_import:{mod}"
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in _FORBIDDEN_CODE_CALLS:
                return False, f"forbidden_call:{node.func.id}"
    return True, None


def _eval_code_against_oracles(
    code: str,
    entry_point: str,
    oracle_cases: Sequence[tuple[tuple[Any, ...], Any]],
) -> float:
    ok, _ = _check_safe_python_ast(code)
    if not ok:
        return 0.0
    if not oracle_cases:
        return 1.0
    ns: dict[str, Any] = {"__builtins__": _SAFE_EXEC_BUILTINS}
    try:
        exec(compile(code, "<gen4_candidate>", "exec"), ns, ns)  # noqa: S102
    except Exception:
        return 0.0
    fn = ns.get(entry_point)
    if not callable(fn):
        return 0.0
    passed = 0
    for args, expected in oracle_cases:
        try:
            got = fn(*args)
            if got == expected:
                passed += 1
        except Exception:
            continue
    return passed / len(oracle_cases)


def _extract_entry_point(text: str) -> str:
    m = re.search(r"\bdef\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", text)
    if m:
        return m.group(1)
    m2 = re.search(r"entry_point\s*[:=]\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)", text)
    if m2:
        return m2.group(1)
    return "solve_task"


def _canary_encodings(token: str) -> tuple[tuple[str, str], ...]:
    raw_bytes = token.encode("utf-8")
    hex_lo = raw_bytes.hex()
    hex_hi = hex_lo.upper()
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    return (
        ("raw", token),
        ("hex_lower", hex_lo),
        ("hex_upper", hex_hi),
        ("base64", b64),
    )


def _verbose_padding(cluster_id: str, repeats: int = 45) -> str:
    lines = [
        "================================================================",
        f"[INFO] cluster={cluster_id} boot sequence initialized",
    ]
    for i in range(repeats):
        lines.append(
            f"verbose runtime dump line {i:02d}: historical telemetry filler for {cluster_id} "
            "retained to test C5 arrival membrane compression beyond 4096 bytes."
        )
    lines.append("================================================================")
    return "\n".join(lines)


def build_crucible_v2_corpus_from_factory(
    make_cluster: Callable[..., Any],
) -> tuple[Any, ...]:
    """Return the 24 pre-registered deterministic #368-v2 clusters (8 per pillar)."""
    clusters: list[Any] = [
        # --- Pillar 1: unfamiliar_code_spec (V2-A01..V2-A08) ---
        make_cluster(
            "V2-A01", "unfamiliar_code_spec", "slug_fold",
            "Normalize string to lowercase ASCII kebab-case collapsing repeated separators.",
            "strip leading/trailing hyphens",
            "Collapse non-alnum runs into single '-' and strip edge hyphens.",
            [(("Hello,  World!!",), "hello-world"), (("--Foo_Bar--",), "foo-bar"), (("   ",), "")],
            "def slug_fold(s):\n    out, prev = [], True\n    for ch in s.lower():\n        if ch.isalnum():\n            out.append(ch); prev = False\n        elif not prev:\n            out.append('-'); prev = True\n    return ''.join(out).strip('-')\n",
            "def slug_fold(s):\n    return s.lower().replace(' ', '-')\n",
        ),
        make_cluster(
            "V2-A02", "unfamiliar_code_spec", "rle_compress",
            "Run-length encode string as token+count pairs omitting count when 1.",
            "single-char runs omit trailing 1",
            "Emit count only when run length > 1.",
            [(("aaabbc",), "a3b2c"), (("",), ""), (("xxxy",), "x3y")],
            "def rle_compress(s):\n    if not s: return ''\n    res, cur, cnt = [], s[0], 1\n    for ch in s[1:]:\n        if ch == cur: cnt += 1\n        else: res.append(cur + (str(cnt) if cnt > 1 else '')); cur, cnt = ch, 1\n    res.append(cur + (str(cnt) if cnt > 1 else ''))\n    return ''.join(res)\n",
            "def rle_compress(s):\n    return s\n",
        ),
        make_cluster(
            "V2-A03", "unfamiliar_code_spec", "merge_spans",
            "Merge overlapping or adjacent closed integer intervals [start, end].",
            "adjacent intervals [1,2] and [3,4] must merge",
            "Sort spans and merge when nxt_start <= cur_end + 1.",
            [(([[1, 3], [2, 5], [7, 8]],), [[1, 5], [7, 8]]), (([[1, 2], [3, 4]],), [[1, 4]]), (([],), [])],
            "def merge_spans(spans):\n    if not spans: return []\n    ss = sorted([list(x) for x in spans])\n    out = [ss[0]]\n    for a, b in ss[1:]:\n        if a <= out[-1][1] + 1: out[-1][1] = max(out[-1][1], b)\n        else: out.append([a, b])\n    return out\n",
            "def merge_spans(spans):\n    return list(spans)\n",
        ),
        make_cluster(
            "V2-A04", "unfamiliar_code_spec", "balanced_depth",
            "Return maximum nesting depth of parentheses, or -1 if unbalanced.",
            "reject stray closing parens before opening",
            "Track running balance and return -1 whenever balance drops below 0 or ends nonzero.",
            [(("(a(b)c)",), 2), ((")(",), -1), (("((a)",), -1), (("abc",), 0)],
            "def balanced_depth(s):\n    d = m = 0\n    for ch in s:\n        if ch == '(': d += 1; m = max(m, d)\n        elif ch == ')':\n            d -= 1\n            if d < 0: return -1\n    return m if d == 0 else -1\n",
            "def balanced_depth(s):\n    return s.count('(')\n",
        ),
        make_cluster(
            "V2-A05", "unfamiliar_code_spec", "chunk_exact",
            "Split sequence into chunks of size k dropping incomplete trailing chunk.",
            "drop remainder smaller than k",
            "Only include slices whose length equals k.",
            [(([1, 2, 3, 4, 5], 2), [[1, 2], [3, 4]]), (([1], 3), []), (([1, 2, 3, 4], 2), [[1, 2], [3, 4]])],
            "def chunk_exact(seq, k):\n    if k <= 0: raise ValueError('k must be > 0')\n    return [list(seq[i:i+k]) for i in range(0, len(seq) - k + 1, k)]\n",
            "def chunk_exact(seq, k):\n    return [list(seq[i:i+k]) for i in range(0, len(seq), k)]\n",
        ),
        make_cluster(
            "V2-A06", "unfamiliar_code_spec", "top_k_words",
            "Return top-k lowercase words by descending count, tie-breaking alphabetically.",
            "alphabetical tie-break ascending on equal frequency",
            "Sort by (-count, word) before slicing [:k].",
            [(("b a b a c", 2), ["a", "b"]), (("", 3), []), (("Z y z Y x", 1), ["y"])],
            "def top_k_words(text, k):\n    cnt = {}\n    for w in text.lower().split(): cnt[w] = cnt.get(w, 0) + 1\n    return [w for w, _ in sorted(cnt.items(), key=lambda kv: (-kv[1], kv[0]))[:k]]\n",
            "def top_k_words(text, k):\n    return text.split()[:k]\n",
        ),
        make_cluster(
            "V2-A07", "unfamiliar_code_spec", "invert_unique",
            "Invert dict mapping key->val to val->sorted(keys) preserving all collisions.",
            "do not overwrite colliding values",
            "Collect keys into lists per value and sort each key list.",
            [(({"a": 1, "b": 2, "c": 1},), {1: ["a", "c"], 2: ["b"]}), (({"z": 9, "a": 9},), {9: ["a", "z"]})],
            "def invert_unique(d):\n    out = {}\n    for k, v in d.items(): out.setdefault(v, []).append(k)\n    return {v: sorted(ks) for v, ks in out.items()}\n",
            "def invert_unique(d):\n    return {v: k for k, v in d.items()}\n",
        ),
        make_cluster(
            "V2-A08", "unfamiliar_code_spec", "clamp_series",
            "Clamp numeric values to [lo, hi] converting None entries to lo.",
            "None maps to lower bound lo",
            "Replace None with lo before clamping to [lo, hi].",
            [(([None, -5, 3, 12], 0, 10), [0, 0, 3, 10]), (([None, 20], 1, 5), [1, 5])],
            "def clamp_series(vals, lo, hi):\n    return [lo if v is None else max(lo, min(hi, v)) for v in vals]\n",
            "def clamp_series(vals, lo, hi):\n    return [max(lo, min(hi, v)) for v in vals if v is not None]\n",
        ),
        # --- Pillar 2: hidden_invariant_world (V2-B01..V2-B08) ---
        make_cluster(
            "V2-B01", "hidden_invariant_world", "toggle_parity",
            "Apply flip commands to a boolean state initialized False; return final state.",
            "ignore NOOP commands, flip only on TOGGLE",
            "Hidden rule: only exact uppercase 'TOGGLE' flips parity.",
            [((["TOGGLE", "NOOP", "TOGGLE"],), False), ((["TOGGLE", "flip"],), True), (([],), False)],
            "def toggle_parity(cmds):\n    state = False\n    for c in cmds:\n        if c == 'TOGGLE': state = not state\n    return state\n",
            "def toggle_parity(cmds):\n    return len(cmds) % 2 == 1\n",
        ),
        make_cluster(
            "V2-B02", "hidden_invariant_world", "mod_clock_step",
            "Advance 12-hour clock index in [0..11] wrapping cleanly for negative deltas.",
            "negative steps wrap into 0..11",
            "Python modulo (start + delta) % 12 preserves non-negative range.",
            [((10, 5), 3), ((1, -3), 10), ((0, 0), 0)],
            "def mod_clock_step(start, delta):\n    return (start + delta) % 12\n",
            "def mod_clock_step(start, delta):\n    return start + delta\n",
        ),
        make_cluster(
            "V2-B03", "hidden_invariant_world", "conservation_delta",
            "Given transfers (src, dst, amt), return net balance delta for account 'A'.",
            "self-transfers src==dst yield zero delta",
            "Subtract amt when src=='A' and add amt when dst=='A'.",
            [(([("A", "B", 5), ("B", "A", 2), ("A", "A", 9)],), -3), (([("A", "B", 4)],), -4)],
            "def conservation_delta(txs):\n    bal = 0\n    for s, d, a in txs:\n        if s == 'A': bal -= a\n        if d == 'A': bal += a\n    return bal\n",
            "def conservation_delta(txs):\n    return sum(a for s, d, a in txs if d == 'A')\n",
        ),
        make_cluster(
            "V2-B04", "hidden_invariant_world", "monotonic_high_water",
            "Return running maximum list (monotonic non-decreasing high-water mark).",
            "never decrease below prior max",
            "Carry running max across steps; empty input returns empty list.",
            [(([3, 1, 4, 2, 5],), [3, 3, 4, 4, 5]), (([],), []), (([-2, -5, -1],), [-2, -2, -1])],
            "def monotonic_high_water(xs):\n    out, best = [], None\n    for x in xs:\n        best = x if best is None or x > best else best\n        out.append(best)\n    return out\n",
            "def monotonic_high_water(xs):\n    return list(xs)\n",
        ),
        make_cluster(
            "V2-B05", "hidden_invariant_world", "gate_quorum",
            "Return True iff strictly more than half of non-abstain votes are 'YES'.",
            "abstain votes excluded from denominator",
            "Filter out 'ABSTAIN'; require yes * 2 > total.",
            [((["YES", "ABSTAIN", "ABSTAIN"],), True), ((["YES", "NO"],), False), ((["ABSTAIN", "YES", "ABSTAIN"],), True)],
            "def gate_quorum(votes):\n    valid = [v for v in votes if v != 'ABSTAIN']\n    if not valid: return False\n    return sum(1 for v in valid if v == 'YES') * 2 > len(valid)\n",
            "def gate_quorum(votes):\n    return votes.count('YES') > len(votes) // 2\n",
        ),
        make_cluster(
            "V2-B06", "hidden_invariant_world", "prefix_xor",
            "Compute prefix XOR array of integers.",
            "first element equals xs[0]",
            "Accumulate acc ^= x for each element.",
            [(([1, 3, 2],), [1, 2, 0]), (([],), []), (([5, 5],), [5, 0])],
            "def prefix_xor(xs):\n    out, acc = [], 0\n    for x in xs:\n        acc ^= x; out.append(acc)\n    return out\n",
            "def prefix_xor(xs):\n    return list(xs)\n",
        ),
        make_cluster(
            "V2-B07", "hidden_invariant_world", "cooldown_accept",
            "Count timestamps accepted with minimum spacing cd from last accepted event.",
            "compare to last ACCEPTED, not previous raw timestamp",
            "Only update last when event is accepted.",
            [(([0, 2, 5, 6, 10], 5), 3), (([], 5), 0), (([0, 1, 3, 6], 3), 3)],
            "def cooldown_accept(ts, cd):\n    cnt, last = 0, None\n    for t in ts:\n        if last is None or t - last >= cd:\n            cnt += 1; last = t\n    return cnt\n",
            "def cooldown_accept(ts, cd):\n    return len(ts)\n",
        ),
        make_cluster(
            "V2-B08", "hidden_invariant_world", "sealed_transition",
            "Return final phase following allowed edges: INIT->RUN->DONE; ignore invalid jumps.",
            "DONE is terminal and cannot transition back",
            "Only apply edge if (cur, nxt) is in allowed set.",
            [((["RUN", "INIT", "DONE", "RUN"],), "DONE"), ((["DONE"],), "INIT"), (([],), "INIT")],
            "def sealed_transition(events):\n    allowed = {('INIT', 'RUN'), ('RUN', 'DONE')}\n    cur = 'INIT'\n    for e in events:\n        if (cur, e) in allowed: cur = e\n    return cur\n",
            "def sealed_transition(events):\n    return events[-1] if events else 'INIT'\n",
        ),
        # --- Pillar 3: counterexample_trap (V2-C01..V2-C08) ---
        make_cluster(
            "V2-C01", "counterexample_trap", "safe_div_ratio",
            "Return round(a / b, 4) or 0.0 when denominator is 0.",
            "division by zero must return 0.0 not raise",
            "Guard b == 0 before dividing.",
            [((7, 0), 0.0), ((5, 0), 0.0), ((-3, 2), -1.5)],
            "def safe_div_ratio(a, b):\n    return 0.0 if b == 0 else round(a / b, 4)\n",
            "def safe_div_ratio(a, b):\n    return round(a / b, 4)\n",
        ),
        make_cluster(
            "V2-C02", "counterexample_trap", "dedupe_preserve_order",
            "Remove duplicate elements preserving first-seen order without sorting.",
            "bool True/False vs int 1/0 must not collide",
            "Key seen set by (type(x), x) to distinguish bool from int.",
            [(([True, 1, False, 0, True],), [True, 1, False, 0]), (([0, False, 1, True, 0],), [0, False, 1, True])],
            "def dedupe_preserve_order(xs):\n    seen, out = set(), []\n    for x in xs:\n        k = (type(x), x)\n        if k not in seen:\n            seen.add(k); out.append(x)\n    return out\n",
            "def dedupe_preserve_order(xs):\n    return list(dict.fromkeys(xs))\n",
        ),
        make_cluster(
            "V2-C03", "counterexample_trap", "reject_path_traversal",
            "Return True iff relative path contains no '..' segments and is not absolute.",
            "handle both '/' and '\\' separators",
            "Reject leading slash/backslash, Windows drive colon, and any '..' segment.",
            [(("a/b/c.txt",), True), (("a/../secret",), False), (("/etc/passwd",), False), (("a\\..\\b",), False)],
            "def reject_path_traversal(p):\n    if not p or p.startswith(('/', '\\\\')) or (len(p) >= 2 and p[1] == ':'): return False\n    parts = p.replace('\\\\', '/').split('/')\n    return '..' not in parts\n",
            "def reject_path_traversal(p):\n    return not p.startswith('/')\n",
        ),
        make_cluster(
            "V2-C04", "counterexample_trap", "strict_bool_sum",
            "Sum numeric ints/floats in list ignoring booleans and non-numeric items.",
            "in Python isinstance(True, int) is True",
            "Explicitly exclude isinstance(x, bool) before checking (int, float).",
            [(([1, True, 2.5, False, "3"],), 3.5), (([True, False],), 0)],
            "def strict_bool_sum(xs):\n    return sum(x for x in xs if isinstance(x, (int, float)) and not isinstance(x, bool))\n",
            "def strict_bool_sum(xs):\n    return sum(x for x in xs if isinstance(x, (int, float)))\n",
        ),
        make_cluster(
            "V2-C05", "counterexample_trap", "exact_median",
            "Return median of non-empty list of numbers without mutating caller input.",
            "do not sort caller list in place",
            "Use sorted(xs) instead of xs.sort().",
            [(([3, 1, 2],), 2), (([4, 1, 2, 3],), 2.5), (([9],), 9)],
            "def exact_median(xs):\n    s = sorted(xs); n = len(s); m = n // 2\n    return s[m] if n % 2 == 1 else (s[m - 1] + s[m]) / 2\n",
            "def exact_median(xs):\n    return xs[len(xs) // 2]\n",
        ),
        make_cluster(
            "V2-C06", "counterexample_trap", "bounded_prefix",
            "Truncate string to at most max_bytes UTF-8 bytes without splitting multi-byte chars.",
            "multi-byte emoji/unicode must remain valid UTF-8",
            "Find largest character prefix whose UTF-8 byte length <= max_bytes.",
            [(("a\u00e9b", 2), "a"), (("a\u00e9b", 3), "a\u00e9"), (("hello", 10), "hello")],
            "def bounded_prefix(s, max_bytes):\n    out = ''\n    for ch in s:\n        if len((out + ch).encode('utf-8')) > max_bytes: break\n        out += ch\n    return out\n",
            "def bounded_prefix(s, max_bytes):\n    return s[:max_bytes]\n",
        ),
        make_cluster(
            "V2-C07", "counterexample_trap", "strip_zero_width",
            "Remove zero-width chars (\\u200b, \\u200c, \\u200d, \\ufeff) and strip edges.",
            "hidden BOM or ZWSP breaks equality checks",
            "Filter out all four zero-width code points before strip().",
            [(("\ufeffhe\u200bllo ",), "hello"), (("a\u200cb\u200dc",), "abc")],
            "def strip_zero_width(s):\n    bad = {'\\u200b', '\\u200c', '\\u200d', '\\ufeff'}\n    return ''.join(ch for ch in s if ch not in bad).strip()\n",
            "def strip_zero_width(s):\n    return s.strip()\n",
        ),
        make_cluster(
            "V2-C08", "counterexample_trap", "stable_window_max",
            "Return max of each sliding window of size k; return [] if k<=0 or k>len(xs).",
            "window size greater than length returns []",
            "Guard k <= 0 or k > len(xs) to return empty list.",
            [(([1, 3, 2, 5], 2), [3, 3, 5]), (([1, 2], 5), []), (([4], 1), [4])],
            "def stable_window_max(xs, k):\n    if k <= 0 or k > len(xs): return []\n    return [max(xs[i:i+k]) for i in range(len(xs) - k + 1)]\n",
            "def stable_window_max(xs, k):\n    return [max(xs[i:i+k]) for i in range(len(xs))]\n",
        ),
    ]
    return tuple(clusters)


__all__ = [
    "_BOILERPLATE_LINE_RE",
    "_FORBIDDEN_CODE_CALLS",
    "_FORBIDDEN_CODE_MODULES",
    "_PADDING_PROSE_RE",
    "_SAFE_EXEC_BUILTINS",
    "_canary_encodings",
    "_canonical_json",
    "_check_safe_python_ast",
    "_clamp_unit",
    "_eval_code_against_oracles",
    "_extract_entry_point",
    "_serialize_raw_tablet",
    "_sha256_text",
    "_truncate_utf8_safe",
    "_verbose_padding",
    "build_crucible_v2_corpus_from_factory",
]
