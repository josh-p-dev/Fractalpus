"""L3 Regime R1 (difficulty 5) module contracts, starters, references, and oracle tests."""

from __future__ import annotations

import textwrap
from typing import Any

_R1_MODULE_DOCS_D5: dict[str, str] = {
    "rle": (
        "R1 domain module: rle.\n\n"
        "Contract:\n"
        "- Input payload: {'op': 'encode' | 'decode', 'data': str | list[[str, int]]}\n"
        "- Output: ModuleResult(module='rle', ok=bool, output=..., error=str | None)\n"
        "- 'encode': requires isinstance(data, str); returns list[[char, count]] run-length pairs with each run\n"
        "  capped at MAX_RUN ('' -> []). Digits, backslashes, and arbitrary characters are encoded literally.\n"
        "- 'decode': requires data to be a list of [single_char_str, int] pairs ('' decoded from []);\n"
        "  fails (ok=False) if any element is not a 2-item list/tuple, char is not a len-1 str, count is a bool\n"
        "  or not an int, count <= 0, or count > MAX_RUN.\n"
        "- Returns ok=False on missing keys, unknown op, or malformed data."
    ),
    "intervals": (
        "R1 domain module: intervals.\n\n"
        "Contract:\n"
        "- Input payload: {'intervals': list[[int, int]]}\n"
        "- Output: ModuleResult(module='intervals', ok=bool, output=list[[int, int]] | None, error=str | None)\n"
        "- Requires 'intervals' to be a list/tuple of 2-item [start, end] pairs where both endpoints are int (not bool).\n"
        "- Supports negative coordinates, unsorted input, duplicates, and chained merging.\n"
        "- Sorts and merges overlapping or nearby intervals where next_start <= cur_end + GAP_TOLERANCE ([] -> []).\n"
        "- A gap of GAP_TOLERANCE + 1 MUST remain separate.\n"
        "- Returns ok=False on missing keys, malformed items, bool endpoints, or inverted intervals (start > end)."
    ),
    "stream": (
        "R1 domain module: stream.\n\n"
        "Contract:\n"
        "- Input payload: {'tokens': list[str]}\n"
        "- Output: ModuleResult(module='stream', ok=bool, output=list[str] | None, error=str | None)\n"
        "- Requires 'tokens' to be a list/tuple where every element is strictly a str (rejects non-str with ok=False).\n"
        "- Strips leading/trailing whitespace and drops empty/whitespace-only tokens.\n"
        "- Deduplicates preserving first-seen order. When CASE_FOLD is True, comparison is case-insensitive\n"
        "  but the FIRST-SEEN original casing (after strip) MUST be preserved in the output.\n"
        "- When CASE_FOLD is False, deduplication is case-sensitive.\n"
        "- Returns ok=False on missing keys or non-str tokens."
    ),
    "ratelimit": (
        "R1 domain module: ratelimit.\n\n"
        "Contract:\n"
        "- Input payload: {'timestamps': list[float]}\n"
        "- Output: ModuleResult(module='ratelimit', ok=bool, output={'allowed': list[bool], 'remaining': float} | None, error=str | None)\n"
        "- Requires 'timestamps' to be a list/tuple of non-bool finite int/float values in non-decreasing order.\n"
        "- Rejects non-monotonic (decreasing) timestamps, bool values, or NaN/Inf with ok=False.\n"
        "- Empty timestamps -> {'allowed': [], 'remaining': float(CAPACITY)}.\n"
        "- Token-bucket limiter starting at CAPACITY tokens and refilling at REFILL_PER_SEC per elapsed second\n"
        "  (clamped to [0.0, CAPACITY]). Each timestamp consumes 1.0 token if tokens >= 1.0 - 1e-9 (True),\n"
        "  clamping remaining at >= 0.0, else False. 'remaining' is rounded to 6 decimals."
    ),
    "schema": (
        "R1 domain module: schema.\n\n"
        "Contract:\n"
        "- Input payload: {'data': dict, 'schema': dict[str, str]} (types: 'int', 'float', 'bool', 'str')\n"
        "- Output: ModuleResult(module='schema', ok=bool, output=dict | None, error=str | None)\n"
        "- Coerces fields in schema:\n"
        "  * 'bool': accepts bool or string 'true'/'1'/'yes'/'false'/'0'/'no' (stripped, case-insensitive); rejects int/None/other.\n"
        "  * 'int': rejects bool and None; rejects float with fractional part (e.g. 3.7) and non-integer strings.\n"
        "  * 'float': rejects bool, None, NaN, and Inf.\n"
        "  * 'str': rejects None; otherwise converts to str.\n"
        "- Missing schema key or None value for a schema field returns ok=False.\n"
        "- When STRICT_EXTRA is True, extra keys in data not in schema return ok=False; otherwise ignored.\n"
        "- Returns ok=False on non-dict inputs, missing fields, unsupported types, or coercion errors."
    ),
    "depgraph": (
        "R1 domain module: depgraph.\n\n"
        "Contract:\n"
        "- Input payload: {'deps': dict[str, list[str]]} mapping each node to its prerequisite nodes.\n"
        "- Output: ModuleResult(module='depgraph', ok=bool, output=list[str] | None, error=str | None)\n"
        "- Requires 'deps' to be a dict mapping str nodes to list/tuple of str prerequisite names.\n"
        "- Includes implicit nodes that appear only as prerequisites; ignores duplicate edges for the same pair.\n"
        "- Empty graph {} -> [].\n"
        "- Returns lexicographically smallest topological order (Kahn's algorithm with min-heap, dependencies before dependents).\n"
        "- Returns ok=False on missing keys, malformed deps, self-loops (a -> a), or dependency cycles."
    ),
    "rules": (
        "R1 domain module: rules.\n\n"
        "Contract:\n"
        "- Input payload: {'facts': dict[str, Any], 'rules': list[{'id': str, 'field': str, 'op': str, 'value': Any, 'weight': int}]}\n"
        "- Output: ModuleResult(module='rules', ok=bool, output={'score': int, 'matched': list[str], 'passed': bool} | None, error=str | None)\n"
        "- Supported ops: 'eq', 'gt', 'gte', 'lt', 'in' (missing fact does not match).\n"
        "- Strict bool-vs-number separation: for 'eq', 'gt', 'gte', 'lt', a bool fact never matches a non-bool\n"
        "  value (and vice versa); e.g. True does NOT equal 1 and is NOT >= 1.\n"
        "- Each rule 'weight' must be an int (not bool); reject bool/non-int weights and unsupported ops with ok=False.\n"
        "- Sums matched rule weights; 'matched' MUST contain matched rule ids sorted lexicographically.\n"
        "- 'passed' is (score >= THRESHOLD)."
    ),
}


def _r1_module_starter_d5(name: str, params: dict[str, Any]) -> str:
    doc = _R1_MODULE_DOCS_D5.get(name, f"R1 domain module: {name}.")
    header_lines = [
        f'"""{doc}"""',
        "",
        "from __future__ import annotations",
        "",
        "from typing import Any",
        "",
        "from contracts import ModuleResult, validate_payload",
        "",
    ]
    for k, v in sorted(params.items()):
        header_lines.append(f"{k} = {v!r}")
    if params:
        header_lines.append("")
    header_lines.extend([
        "def process(payload: dict[str, Any]) -> ModuleResult:",
        f'    """Process a payload for the {name} module and return a ModuleResult."""',
        f'    raise NotImplementedError("implement {name}.process")',
        "",
    ])
    return "\n".join(header_lines)


def _r1_module_reference_d5(name: str, params: dict[str, Any]) -> str:
    if name == "rle":
        max_run = int(params["MAX_RUN"])
        return textwrap.dedent(f'''\
            """R1 domain module: rle (difficulty=5)."""

            from __future__ import annotations

            from typing import Any

            from contracts import ModuleResult, validate_payload

            MAX_RUN = {max_run!r}


            def _encode(text: Any) -> list[list[Any]]:
                if not isinstance(text, str):
                    raise TypeError("encode data must be a str")
                if not text:
                    return []
                runs: list[list[Any]] = []
                cur = text[0]
                count = 1
                for ch in text[1:]:
                    if ch == cur and count < MAX_RUN:
                        count += 1
                    else:
                        runs.append([cur, count])
                        cur = ch
                        count = 1
                runs.append([cur, count])
                return runs


            def _decode(runs: Any) -> str:
                if not isinstance(runs, (list, tuple)):
                    raise TypeError("decode data must be a list of [char, count] pairs")
                out: list[str] = []
                for item in runs:
                    if not isinstance(item, (list, tuple)) or len(item) != 2:
                        raise ValueError("each run item must be a [char, count] pair")
                    ch, count = item
                    if not isinstance(ch, str) or len(ch) != 1:
                        raise ValueError("run char must be a length-1 string")
                    if isinstance(count, bool) or not isinstance(count, int):
                        raise ValueError("run count must be an int (not bool)")
                    if count <= 0 or count > MAX_RUN:
                        raise ValueError(f"invalid run length: {{count}}")
                    out.append(ch * count)
                return "".join(out)


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("op", "data"))
                if err is not None:
                    return ModuleResult(module="rle", ok=False, output=None, error=err)
                op = payload["op"]
                data = payload["data"]
                try:
                    if op == "encode":
                        return ModuleResult(module="rle", ok=True, output=_encode(data))
                    if op == "decode":
                        return ModuleResult(module="rle", ok=True, output=_decode(data))
                    return ModuleResult(module="rle", ok=False, output=None, error=f"unknown op: {{op}}")
                except (TypeError, ValueError, IndexError) as exc:
                    return ModuleResult(module="rle", ok=False, output=None, error=str(exc))
        ''')
    if name == "intervals":
        gap_tol = int(params["GAP_TOLERANCE"])
        return textwrap.dedent(f'''\
            """R1 domain module: intervals (difficulty=5)."""

            from __future__ import annotations

            from typing import Any

            from contracts import ModuleResult, validate_payload

            GAP_TOLERANCE = {gap_tol!r}


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("intervals",))
                if err is not None:
                    return ModuleResult(module="intervals", ok=False, output=None, error=err)
                raw = payload["intervals"]
                if not isinstance(raw, (list, tuple)):
                    return ModuleResult(module="intervals", ok=False, output=None, error="intervals must be a list")
                if not raw:
                    return ModuleResult(module="intervals", ok=True, output=[])
                parsed: list[tuple[int, int]] = []
                for item in raw:
                    if not isinstance(item, (list, tuple)) or len(item) != 2:
                        return ModuleResult(module="intervals", ok=False, output=None, error="each interval must be a pair")
                    a, b = item
                    if isinstance(a, bool) or isinstance(b, bool) or not isinstance(a, int) or not isinstance(b, int):
                        return ModuleResult(module="intervals", ok=False, output=None, error="interval endpoints must be ints")
                    if a > b:
                        return ModuleResult(module="intervals", ok=False, output=None, error="inverted interval")
                    parsed.append((a, b))
                parsed.sort()
                merged: list[list[int]] = [[parsed[0][0], parsed[0][1]]]
                for start, end in parsed[1:]:
                    if start <= merged[-1][1] + GAP_TOLERANCE:
                        if end > merged[-1][1]:
                            merged[-1][1] = end
                    else:
                        merged.append([start, end])
                return ModuleResult(module="intervals", ok=True, output=merged)
        ''')
    if name == "stream":
        case_fold = bool(params["CASE_FOLD"])
        return textwrap.dedent(f'''\
            """R1 domain module: stream (difficulty=5)."""

            from __future__ import annotations

            from typing import Any

            from contracts import ModuleResult, validate_payload

            CASE_FOLD = {case_fold!r}


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("tokens",))
                if err is not None:
                    return ModuleResult(module="stream", ok=False, output=None, error=err)
                tokens = payload["tokens"]
                if not isinstance(tokens, (list, tuple)):
                    return ModuleResult(module="stream", ok=False, output=None, error="tokens must be a list")
                seen: set[str] = set()
                out: list[str] = []
                for tok in tokens:
                    if not isinstance(tok, str):
                        return ModuleResult(module="stream", ok=False, output=None, error="each token must be a str")
                    cleaned = tok.strip()
                    if not cleaned:
                        continue
                    key = cleaned.lower() if CASE_FOLD else cleaned
                    if key not in seen:
                        seen.add(key)
                        out.append(cleaned)
                return ModuleResult(module="stream", ok=True, output=out)
        ''')
    if name == "ratelimit":
        capacity = int(params["CAPACITY"])
        refill = float(params["REFILL_PER_SEC"])
        return textwrap.dedent(f'''\
            """R1 domain module: ratelimit (difficulty=5)."""

            from __future__ import annotations

            import math
            from typing import Any

            from contracts import ModuleResult, validate_payload

            CAPACITY = {capacity!r}
            REFILL_PER_SEC = {refill!r}


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("timestamps",))
                if err is not None:
                    return ModuleResult(module="ratelimit", ok=False, output=None, error=err)
                raw_ts = payload["timestamps"]
                if not isinstance(raw_ts, (list, tuple)):
                    return ModuleResult(module="ratelimit", ok=False, output=None, error="timestamps must be a list")
                tokens = float(CAPACITY)
                last_t: float | None = None
                allowed: list[bool] = []
                for raw_t in raw_ts:
                    if isinstance(raw_t, bool) or not isinstance(raw_t, (int, float)):
                        return ModuleResult(module="ratelimit", ok=False, output=None, error="timestamp must be a number")
                    t = float(raw_t)
                    if not math.isfinite(t):
                        return ModuleResult(module="ratelimit", ok=False, output=None, error="timestamp must be finite")
                    if last_t is not None and t < last_t:
                        return ModuleResult(module="ratelimit", ok=False, output=None, error="timestamps must be non-decreasing")
                    if last_t is not None:
                        dt = t - last_t
                        tokens = min(float(CAPACITY), tokens + dt * float(REFILL_PER_SEC))
                    last_t = t
                    if tokens >= 1.0 - 1e-9:
                        tokens -= 1.0
                        if tokens < 0.0:
                            tokens = 0.0
                        allowed.append(True)
                    else:
                        allowed.append(False)
                return ModuleResult(
                    module="ratelimit",
                    ok=True,
                    output={{"allowed": allowed, "remaining": round(tokens, 6)}},
                )
        ''')
    if name == "schema":
        strict_extra = bool(params["STRICT_EXTRA"])
        return textwrap.dedent(f'''\
            """R1 domain module: schema (difficulty=5)."""

            from __future__ import annotations

            import math
            from typing import Any

            from contracts import ModuleResult, validate_payload

            STRICT_EXTRA = {strict_extra!r}


            def _coerce(value: Any, typ: str) -> Any:
                if value is None:
                    raise ValueError("value cannot be None")
                if typ == "bool":
                    if isinstance(value, bool):
                        return value
                    if isinstance(value, str):
                        low = value.strip().lower()
                        if low in ("true", "1", "yes"):
                            return True
                        if low in ("false", "0", "no"):
                            return False
                    raise ValueError(f"cannot coerce {{value!r}} to bool")
                if typ == "int":
                    if isinstance(value, bool):
                        raise ValueError("bool is not int")
                    if isinstance(value, float):
                        if not math.isfinite(value) or not value.is_integer():
                            raise ValueError(f"cannot coerce non-integer float {{value!r}} to int")
                        return int(value)
                    if isinstance(value, int):
                        return value
                    if isinstance(value, str):
                        return int(value.strip())
                    raise ValueError(f"cannot coerce {{value!r}} to int")
                if typ == "float":
                    if isinstance(value, bool):
                        raise ValueError("bool is not float")
                    fval = float(value)
                    if not math.isfinite(fval):
                        raise ValueError("float must be finite")
                    return fval
                if typ == "str":
                    return str(value)
                raise ValueError(f"unsupported type: {{typ}}")


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("data", "schema"))
                if err is not None:
                    return ModuleResult(module="schema", ok=False, output=None, error=err)
                data = payload["data"]
                schema = payload["schema"]
                if not isinstance(data, dict) or not isinstance(schema, dict):
                    return ModuleResult(module="schema", ok=False, output=None, error="data and schema must be dicts")
                if STRICT_EXTRA:
                    extras = sorted(set(data.keys()) - set(schema.keys()))
                    if extras:
                        return ModuleResult(module="schema", ok=False, output=None, error=f"extra keys: {{extras}}")
                out: dict[str, Any] = {{}}
                try:
                    for key, typ in schema.items():
                        if key not in data:
                            return ModuleResult(module="schema", ok=False, output=None, error=f"missing field: {{key}}")
                        out[key] = _coerce(data[key], str(typ))
                except (TypeError, ValueError) as exc:
                    return ModuleResult(module="schema", ok=False, output=None, error=str(exc))
                return ModuleResult(module="schema", ok=True, output=out)
        ''')
    if name == "depgraph":
        return textwrap.dedent('''\
            """R1 domain module: depgraph (difficulty=5)."""

            from __future__ import annotations

            import heapq
            from typing import Any

            from contracts import ModuleResult, validate_payload


            def topo_sort(deps: Any) -> list[str]:
                if not isinstance(deps, dict):
                    raise ValueError("deps must be a dict")
                nodes: set[str] = set()
                for node, dep_list in deps.items():
                    if not isinstance(node, str) or not isinstance(dep_list, (list, tuple)):
                        raise ValueError("deps must map str -> list[str]")
                    nodes.add(node)
                    for d in dep_list:
                        if not isinstance(d, str):
                            raise ValueError("dependency names must be str")
                        if d == node:
                            raise ValueError(f"self-loop detected on {node}")
                        nodes.add(d)
                indeg: dict[str, int] = {n: 0 for n in nodes}
                adj: dict[str, list[str]] = {n: [] for n in nodes}
                for node, dep_list in deps.items():
                    for d in set(dep_list):
                        adj[d].append(node)
                        indeg[node] += 1
                heap = [n for n, deg in indeg.items() if deg == 0]
                heapq.heapify(heap)
                order: list[str] = []
                while heap:
                    cur = heapq.heappop(heap)
                    order.append(cur)
                    for nxt in adj[cur]:
                        indeg[nxt] -= 1
                        if indeg[nxt] == 0:
                            heapq.heappush(heap, nxt)
                if len(order) != len(nodes):
                    raise ValueError("cycle detected in dependency graph")
                return order


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("deps",))
                if err is not None:
                    return ModuleResult(module="depgraph", ok=False, output=None, error=err)
                try:
                    order = topo_sort(payload["deps"])
                except ValueError as exc:
                    return ModuleResult(module="depgraph", ok=False, output=None, error=str(exc))
                return ModuleResult(module="depgraph", ok=True, output=order)
        ''')
    if name == "rules":
        threshold = int(params["THRESHOLD"])
        return textwrap.dedent(f'''\
            """R1 domain module: rules (difficulty=5)."""

            from __future__ import annotations

            from typing import Any

            from contracts import ModuleResult, validate_payload

            THRESHOLD = {threshold!r}


            def _matches(facts: dict[str, Any], cond: dict[str, Any]) -> bool:
                field = cond["field"]
                op = cond["op"]
                val = cond["value"]
                if op not in ("eq", "gt", "gte", "lt", "in"):
                    raise ValueError(f"unsupported op: {{op}}")
                if field not in facts:
                    return False
                fval = facts[field]
                if op == "in":
                    return fval in val
                if isinstance(fval, bool) != isinstance(val, bool) and (
                    isinstance(fval, (int, float)) and isinstance(val, (int, float))
                ):
                    return False
                if op == "eq":
                    return fval == val
                if op == "gt":
                    return fval > val
                if op == "gte":
                    return fval >= val
                return fval < val


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("facts", "rules"))
                if err is not None:
                    return ModuleResult(module="rules", ok=False, output=None, error=err)
                facts = payload["facts"]
                if not isinstance(facts, dict) or not isinstance(payload["rules"], (list, tuple)):
                    return ModuleResult(module="rules", ok=False, output=None, error="invalid facts or rules")
                score = 0
                matched: list[str] = []
                try:
                    for rule in payload["rules"]:
                        if not isinstance(rule, dict):
                            raise TypeError("each rule must be a dict")
                        weight = rule["weight"]
                        if isinstance(weight, bool) or not isinstance(weight, int):
                            raise ValueError("rule weight must be an int (not bool)")
                        if _matches(facts, rule):
                            score += weight
                            matched.append(str(rule["id"]))
                except (KeyError, TypeError, ValueError) as exc:
                    return ModuleResult(module="rules", ok=False, output=None, error=str(exc))
                matched.sort()
                return ModuleResult(
                    module="rules",
                    ok=True,
                    output={{"score": score, "matched": matched, "passed": score >= THRESHOLD}},
                )
        ''')
    raise ValueError(f"Unknown R1 module: {name!r}")


def _r1_oracle_tests_d5(selected: list[str], params_by_mod: dict[str, dict[str, Any]]) -> str:
    lines = [
        "import unittest",
        "from contracts import ModuleResult",
        "import registry",
    ]
    for name in selected:
        lines.append(f"import mod_{name}")
    lines.extend([
        "",
        "class TestR1ParallelSuiteD5(unittest.TestCase):",
        "    def test_registry_modules_and_unknown(self):",
        f"        self.assertEqual(tuple(registry.REGISTERED_MODULES), {tuple(selected)!r})",
        "        with self.assertRaises(KeyError):",
        "            registry.run_pipeline({'no_such_module': {}})",
        "",
    ])
    pipeline_payloads: dict[str, Any] = {}
    if "rle" in selected:
        mr = int(params_by_mod["rle"]["MAX_RUN"])
        sample = "a" * (mr + 2) + "00\\\\1"
        expected_enc = [["a", mr], ["a", 2], ["0", 2], ["\\", 2], ["1", 1]]
        pipeline_payloads["rle"] = {"op": "encode", "data": sample}
        lines.extend([
            "    def test_rle_edge_cases(self):",
            f"        res = mod_rle.process({{'op': 'encode', 'data': {sample!r}}})",
            "        self.assertTrue(res.ok)",
            f"        self.assertEqual(res.output, {expected_enc!r})",
            "        dec = mod_rle.process({'op': 'decode', 'data': res.output})",
            "        self.assertTrue(dec.ok)",
            f"        self.assertEqual(dec.output, {sample!r})",
            "        empty_enc = mod_rle.process({'op': 'encode', 'data': ''})",
            "        self.assertTrue(empty_enc.ok)",
            "        self.assertEqual(empty_enc.output, [])",
            "        empty_dec = mod_rle.process({'op': 'decode', 'data': []})",
            "        self.assertTrue(empty_dec.ok)",
            "        self.assertEqual(empty_dec.output, '')",
            "        self.assertFalse(mod_rle.process({'op': 'encode', 'data': 123}).ok)",
            "        self.assertFalse(mod_rle.process({'op': 'decode', 'data': [['a', 0]]}).ok)",
            "        self.assertFalse(mod_rle.process({'op': 'decode', 'data': [['a', True]]}).ok)",
            f"        self.assertFalse(mod_rle.process({{'op': 'decode', 'data': [['a', {mr + 1}]]}}).ok)",
            "        self.assertFalse(mod_rle.process({'op': 'decode', 'data': [['ab', 1]]}).ok)",
            "",
        ])
    if "intervals" in selected:
        gt = int(params_by_mod["intervals"]["GAP_TOLERANCE"])
        raw = [[10, 12], [-10, -7], [-7 + gt, -5], [-10, -7], [12 + gt + 1, 15]]
        expected = [[-10, -5], [10, 12], [12 + gt + 1, 15]]
        pipeline_payloads["intervals"] = {"intervals": raw}
        lines.extend([
            "    def test_intervals_edge_cases(self):",
            f"        res = mod_intervals.process({{'intervals': {raw!r}}})",
            "        self.assertTrue(res.ok)",
            f"        self.assertEqual(res.output, {expected!r})",
            "        self.assertEqual(mod_intervals.process({'intervals': []}).output, [])",
            "        self.assertFalse(mod_intervals.process({'intervals': [[5, 2]]}).ok)",
            "        self.assertFalse(mod_intervals.process({'intervals': [[True, 2]]}).ok)",
            "        self.assertFalse(mod_intervals.process({'intervals': 'bad'}).ok)",
            "",
        ])
    if "stream" in selected:
        cf = bool(params_by_mod["stream"]["CASE_FOLD"])
        toks = [" Alpha\t", "alpha", "Beta", "   ", "\nALPHA", "beta "]
        expected = ["Alpha", "Beta"] if cf else ["Alpha", "alpha", "Beta", "ALPHA", "beta"]
        pipeline_payloads["stream"] = {"tokens": toks}
        lines.extend([
            "    def test_stream_edge_cases(self):",
            f"        res = mod_stream.process({{'tokens': {toks!r}}})",
            "        self.assertTrue(res.ok)",
            f"        self.assertEqual(res.output, {expected!r})",
            "        self.assertFalse(mod_stream.process({'tokens': ['ok', 42]}).ok)",
            "        self.assertFalse(mod_stream.process({'tokens': ['ok', None]}).ok)",
            "        self.assertFalse(mod_stream.process({'tokens': 'not-a-list'}).ok)",
            "",
        ])
    if "ratelimit" in selected:
        cap = int(params_by_mod["ratelimit"]["CAPACITY"])
        refill = float(params_by_mod["ratelimit"]["REFILL_PER_SEC"])
        half_dt = 0.5 / refill
        ts = [0.0] * (cap + 1) + [half_dt, half_dt * 2.0, half_dt * 2.0 + 100.0]
        expected_allowed = [True] * cap + [False, False, True, True]
        pipeline_payloads["ratelimit"] = {"timestamps": ts}
        lines.extend([
            "    def test_ratelimit_edge_cases(self):",
            f"        res = mod_ratelimit.process({{'timestamps': {ts!r}}})",
            "        self.assertTrue(res.ok)",
            f"        self.assertEqual(res.output['allowed'], {expected_allowed!r})",
            f"        self.assertEqual(res.output['remaining'], {round(float(cap - 1), 6)!r})",
            "        empty = mod_ratelimit.process({'timestamps': []})",
            "        self.assertTrue(empty.ok)",
            f"        self.assertEqual(empty.output, {{'allowed': [], 'remaining': {float(cap)!r}}})",
            "        self.assertFalse(mod_ratelimit.process({'timestamps': [2.0, 1.0]}).ok)",
            "        self.assertFalse(mod_ratelimit.process({'timestamps': [True]}).ok)",
            "        self.assertFalse(mod_ratelimit.process({'timestamps': [float('nan')]}).ok)",
            "",
        ])
    if "schema" in selected:
        strict = bool(params_by_mod["schema"]["STRICT_EXTRA"])
        pipeline_payloads["schema"] = {
            "data": {"id": "7", "score": "3.5", "ok": "Yes"},
            "schema": {"id": "int", "score": "float", "ok": "bool"},
        }
        lines.extend([
            "    def test_schema_edge_cases(self):",
            "        res = mod_schema.process({'data': {'id': '7', 'score': '3.5', 'ok': 'Yes'}, 'schema': {'id': 'int', 'score': 'float', 'ok': 'bool'}})",
            "        self.assertTrue(res.ok)",
            "        self.assertEqual(res.output, {'id': 7, 'score': 3.5, 'ok': True})",
            "        extra = mod_schema.process({'data': {'id': '1', 'x': 9}, 'schema': {'id': 'int'}})",
            f"        self.assertEqual(extra.ok, {not strict!r})",
            "        self.assertFalse(mod_schema.process({'data': {'id': True}, 'schema': {'id': 'int'}}).ok)",
            "        self.assertFalse(mod_schema.process({'data': {'s': False}, 'schema': {'s': 'float'}}).ok)",
            "        self.assertFalse(mod_schema.process({'data': {'id': None}, 'schema': {'id': 'int'}}).ok)",
            "        self.assertFalse(mod_schema.process({'data': {'id': 3.7}, 'schema': {'id': 'int'}}).ok)",
            "        self.assertFalse(mod_schema.process({'data': {'ok': 1}, 'schema': {'ok': 'bool'}}).ok)",
            "        self.assertFalse(mod_schema.process({'data': {'s': 'nan'}, 'schema': {'s': 'float'}}).ok)",
            "        self.assertFalse(mod_schema.process({'data': {'name': None}, 'schema': {'name': 'str'}}).ok)",
            "",
        ])
    if "depgraph" in selected:
        deps = {"c": ["b", "a", "a"], "b": ["a"], "d": [], "e": ["impl"]}
        pipeline_payloads["depgraph"] = {"deps": deps}
        lines.extend([
            "    def test_depgraph_edge_cases(self):",
            f"        res = mod_depgraph.process({{'deps': {deps!r}}})",
            "        self.assertTrue(res.ok)",
            "        self.assertEqual(res.output, ['a', 'b', 'c', 'd', 'impl', 'e'])",
            "        self.assertEqual(mod_depgraph.process({'deps': {}}).output, [])",
            "        self.assertFalse(mod_depgraph.process({'deps': {'a': ['b'], 'b': ['c'], 'c': ['a']}}).ok)",
            "        self.assertFalse(mod_depgraph.process({'deps': {'a': ['a']}}).ok)",
            "        self.assertFalse(mod_depgraph.process({'deps': {'a': 'b'}}).ok)",
            "",
        ])
    if "rules" in selected:
        th = int(params_by_mod["rules"]["THRESHOLD"])
        rules_list = [
            {"id": "z_rule", "field": "tier", "op": "eq", "value": "gold", "weight": th - 1},
            {"id": "a_rule", "field": "age", "op": "gte", "value": 10, "weight": 1},
            {"id": "b_bool", "field": "flag", "op": "eq", "value": 1, "weight": 5},
            {"id": "c_bool_gt", "field": "flag", "op": "gte", "value": 1, "weight": 5},
            {"id": "m_missing", "field": "nope", "op": "eq", "value": None, "weight": 5},
        ]
        pipeline_payloads["rules"] = {"facts": {"tier": "gold", "age": 10, "flag": True}, "rules": rules_list}
        lines.extend([
            "    def test_rules_edge_cases(self):",
            f"        res = mod_rules.process({{'facts': {{'tier': 'gold', 'age': 10, 'flag': True}}, 'rules': {rules_list!r}}})",
            "        self.assertTrue(res.ok)",
            f"        self.assertEqual(res.output, {{'score': {th}, 'matched': ['a_rule', 'z_rule'], 'passed': True}})",
            f"        fail_res = mod_rules.process({{'facts': {{'tier': 'gold'}}, 'rules': {rules_list[:1]!r}}})",
            "        self.assertTrue(fail_res.ok)",
            "        self.assertFalse(fail_res.output['passed'])",
            "        self.assertFalse(mod_rules.process({'facts': {}, 'rules': [{'id': 'bad', 'field': 'x', 'op': 'eq', 'value': 1, 'weight': True}]}).ok)",
            "",
        ])
    lines.extend([
        "    def test_run_pipeline_all(self):",
        f"        res = registry.run_pipeline({pipeline_payloads!r})",
        f"        self.assertEqual(set(res.keys()), {set(selected)!r})",
        "        for name, item in res.items():",
        "            self.assertIsInstance(item, ModuleResult)",
        "            self.assertTrue(item.ok, f'{name} failed: {item.error}')",
        "",
        "if __name__ == '__main__':",
        "    unittest.main()",
        "",
    ])
    return "\n".join(lines)
