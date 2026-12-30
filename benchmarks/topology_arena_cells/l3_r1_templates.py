"""L3 Regime R1 (difficulty 1-4) module contracts, starters, references, and oracle tests."""

from __future__ import annotations

import textwrap
from typing import Any


def _r1_contracts_source() -> str:
    return textwrap.dedent('''\
        """Shared contracts for R1 parallel domain modules."""

        from __future__ import annotations

        from dataclasses import dataclass
        from typing import Any, Iterable


        @dataclass
        class ModuleResult:
            module: str
            ok: bool
            output: Any
            error: str | None = None


        def validate_payload(payload: dict[str, Any], required_keys: Iterable[str]) -> str | None:
            if not isinstance(payload, dict):
                return "payload must be a dict"
            for key in required_keys:
                if key not in payload:
                    return f"missing key: {key}"
            return None
    ''')


_R1_MODULE_DOCS: dict[str, str] = {
    "rle": (
        "R1 domain module: rle.\n\n"
        "Contract:\n"
        "- Input payload: {'op': 'encode' | 'decode', 'data': str | list[[str, int]]}\n"
        "- Output: ModuleResult(module='rle', ok=bool, output=..., error=str | None)\n"
        "- 'encode': returns list[[char, count]] run-length pairs with each run capped at MAX_RUN ('' -> []).\n"
        "- 'decode': returns decoded str; fails (ok=False) if any count < 0 or count > MAX_RUN.\n"
        "- Returns ok=False on missing keys, unknown op, or malformed data."
    ),
    "intervals": (
        "R1 domain module: intervals.\n\n"
        "Contract:\n"
        "- Input payload: {'intervals': list[[int, int]]}\n"
        "- Output: ModuleResult(module='intervals', ok=bool, output=list[[int, int]] | None, error=str | None)\n"
        "- Sorts and merges overlapping or nearby intervals where next_start <= cur_end + GAP_TOLERANCE ([] -> []).\n"
        "- Returns ok=False on missing keys or inverted intervals (start > end)."
    ),
    "stream": (
        "R1 domain module: stream.\n\n"
        "Contract:\n"
        "- Input payload: {'tokens': list[str]}\n"
        "- Output: ModuleResult(module='stream', ok=bool, output=list[str] | None, error=str | None)\n"
        "- Strips whitespace, drops empty tokens, lowercases when CASE_FOLD is True, and deduplicates preserving first-seen order.\n"
        "- Returns ok=False on missing keys."
    ),
    "ratelimit": (
        "R1 domain module: ratelimit.\n\n"
        "Contract:\n"
        "- Input payload: {'timestamps': list[float]}\n"
        "- Output: ModuleResult(module='ratelimit', ok=bool, output={'allowed': list[bool], 'remaining': float} | None, error=str | None)\n"
        "- Token-bucket limiter starting at CAPACITY tokens and refilling at REFILL_PER_SEC per elapsed second (clamped to CAPACITY, dt >= 0).\n"
        "- Each timestamp consumes 1 token if available (True), else False; 'remaining' is rounded to 6 decimals.\n"
        "- Returns ok=False on missing keys."
    ),
    "schema": (
        "R1 domain module: schema.\n\n"
        "Contract:\n"
        "- Input payload: {'data': dict, 'schema': dict[str, str]} (types: 'int', 'float', 'bool', 'str')\n"
        "- Output: ModuleResult(module='schema', ok=bool, output=dict | None, error=str | None)\n"
        "- Coerces fields in schema ('bool' accepts bool or 'true'/'1'/'yes'/'false'/'0'/'no'; 'int'/'float' reject bool).\n"
        "- When STRICT_EXTRA is True, extra keys in data not in schema return ok=False; otherwise they are ignored.\n"
        "- Returns ok=False on non-dict inputs, missing fields, unsupported types, or coercion errors."
    ),
    "depgraph": (
        "R1 domain module: depgraph.\n\n"
        "Contract:\n"
        "- Input payload: {'deps': dict[str, list[str]]} mapping each node to its prerequisite nodes\n"
        "- Output: ModuleResult(module='depgraph', ok=bool, output=list[str] | None, error=str | None)\n"
        "- Returns lexicographically smallest topological order including all nodes (dependencies before dependents).\n"
        "- Returns ok=False on missing keys or dependency cycles."
    ),
    "rules": (
        "R1 domain module: rules.\n\n"
        "Contract:\n"
        "- Input payload: {'facts': dict[str, Any], 'rules': list[{'id': str, 'field': str, 'op': str, 'value': Any, 'weight': int}]}\n"
        "- Output: ModuleResult(module='rules', ok=bool, output={'score': int, 'matched': list[str], 'passed': bool} | None, error=str | None)\n"
        "- Supported ops: 'eq', 'gt', 'gte', 'lt', 'in' (missing fact does not match).\n"
        "- Sums matched rule weights and records matched ids in order; passed is (score >= THRESHOLD).\n"
        "- Returns ok=False on missing keys, unsupported op, or malformed rules."
    ),
}


def _r1_module_starter(name: str, params: dict[str, Any]) -> str:
    doc = _R1_MODULE_DOCS.get(name, f"R1 domain module: {name}.")
    header_lines = [f'"""{doc}"""', "", "from __future__ import annotations", "", "from typing import Any", "", "from contracts import ModuleResult, validate_payload", ""]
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


def _r1_module_reference(name: str, params: dict[str, Any]) -> str:
    if name == "rle":
        max_run = int(params["MAX_RUN"])
        return textwrap.dedent(f'''\
            """R1 domain module: rle."""

            from __future__ import annotations

            from typing import Any

            from contracts import ModuleResult, validate_payload

            MAX_RUN = {max_run!r}


            def _encode(text: str) -> list[list[Any]]:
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


            def _decode(runs: list[Any]) -> str:
                out: list[str] = []
                for item in runs:
                    ch, count = item[0], int(item[1])
                    if count < 0 or count > MAX_RUN:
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
                        return ModuleResult(module="rle", ok=True, output=_encode(str(data)))
                    if op == "decode":
                        return ModuleResult(module="rle", ok=True, output=_decode(list(data)))
                    return ModuleResult(module="rle", ok=False, output=None, error=f"unknown op: {{op}}")
                except (TypeError, ValueError, IndexError) as exc:
                    return ModuleResult(module="rle", ok=False, output=None, error=str(exc))
        ''')
    if name == "intervals":
        gap_tol = int(params["GAP_TOLERANCE"])
        return textwrap.dedent(f'''\
            """R1 domain module: intervals."""

            from __future__ import annotations

            from typing import Any

            from contracts import ModuleResult, validate_payload

            GAP_TOLERANCE = {gap_tol!r}


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("intervals",))
                if err is not None:
                    return ModuleResult(module="intervals", ok=False, output=None, error=err)
                raw = payload["intervals"]
                if not raw:
                    return ModuleResult(module="intervals", ok=True, output=[])
                parsed = sorted((int(a), int(b)) for a, b in raw)
                for a, b in parsed:
                    if a > b:
                        return ModuleResult(module="intervals", ok=False, output=None, error="inverted interval")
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
            """R1 domain module: stream."""

            from __future__ import annotations

            from typing import Any

            from contracts import ModuleResult, validate_payload

            CASE_FOLD = {case_fold!r}


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("tokens",))
                if err is not None:
                    return ModuleResult(module="stream", ok=False, output=None, error=err)
                seen: set[str] = set()
                out: list[str] = []
                for tok in payload["tokens"]:
                    norm = str(tok).strip()
                    if CASE_FOLD:
                        norm = norm.lower()
                    if not norm:
                        continue
                    if norm not in seen:
                        seen.add(norm)
                        out.append(norm)
                return ModuleResult(module="stream", ok=True, output=out)
        ''')
    if name == "ratelimit":
        capacity = int(params["CAPACITY"])
        refill = float(params["REFILL_PER_SEC"])
        return textwrap.dedent(f'''\
            """R1 domain module: ratelimit."""

            from __future__ import annotations

            from typing import Any

            from contracts import ModuleResult, validate_payload

            CAPACITY = {capacity!r}
            REFILL_PER_SEC = {refill!r}


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("timestamps",))
                if err is not None:
                    return ModuleResult(module="ratelimit", ok=False, output=None, error=err)
                tokens = float(CAPACITY)
                last_t: float | None = None
                allowed: list[bool] = []
                for raw_t in payload["timestamps"]:
                    t = float(raw_t)
                    if last_t is not None:
                        dt = max(0.0, t - last_t)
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
            """R1 domain module: schema."""

            from __future__ import annotations

            from typing import Any

            from contracts import ModuleResult, validate_payload

            STRICT_EXTRA = {strict_extra!r}


            def _coerce(value: Any, typ: str) -> Any:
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
                    return int(value)
                if typ == "float":
                    if isinstance(value, bool):
                        raise ValueError("bool is not float")
                    return float(value)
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
            """R1 domain module: depgraph."""

            from __future__ import annotations

            import heapq
            from typing import Any

            from contracts import ModuleResult, validate_payload


            def topo_sort(deps: dict[str, list[str]]) -> list[str]:
                nodes = set(deps.keys())
                for dep_list in deps.values():
                    nodes.update(dep_list)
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
            """R1 domain module: rules."""

            from __future__ import annotations

            from typing import Any

            from contracts import ModuleResult, validate_payload

            THRESHOLD = {threshold!r}


            def _matches(facts: dict[str, Any], cond: dict[str, Any]) -> bool:
                field = cond["field"]
                op = cond["op"]
                val = cond["value"]
                if field not in facts:
                    return False
                fval = facts[field]
                if op == "eq":
                    return fval == val
                if op == "gt":
                    return fval > val
                if op == "gte":
                    return fval >= val
                if op == "lt":
                    return fval < val
                if op == "in":
                    return fval in val
                raise ValueError(f"unsupported op: {{op}}")


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("facts", "rules"))
                if err is not None:
                    return ModuleResult(module="rules", ok=False, output=None, error=err)
                facts = payload["facts"]
                score = 0
                matched: list[str] = []
                try:
                    for rule in payload["rules"]:
                        if _matches(facts, rule):
                            score += int(rule["weight"])
                            matched.append(str(rule["id"]))
                except (KeyError, TypeError, ValueError) as exc:
                    return ModuleResult(module="rules", ok=False, output=None, error=str(exc))
                return ModuleResult(
                    module="rules",
                    ok=True,
                    output={{"score": score, "matched": matched, "passed": score >= THRESHOLD}},
                )
        ''')
    raise ValueError(f"Unknown R1 module: {name!r}")


def _r1_registry_starter(selected: list[str]) -> str:
    imports = "\n".join(f"import mod_{name}" for name in selected)
    names_tuple = ", ".join(repr(n) for n in selected)
    tuple_expr = f"({names_tuple},)" if len(selected) == 1 else f"({names_tuple})"
    return (
        '"""R1 pipeline registry.\n\n'
        "REGISTERED_MODULES lists all enabled module names; each name maps to mod_<name>.process.\n"
        "run_pipeline(payloads) dispatches each {name: payload} entry to its registered processor,\n"
        "raises KeyError for unknown module names, and returns {name: ModuleResult}.\n"
        '"""\n\n'
        "from __future__ import annotations\n\n"
        "from typing import Any\n\n"
        "from contracts import ModuleResult\n"
        f"{imports}\n\n"
        f"REGISTERED_MODULES: tuple[str, ...] = {tuple_expr}\n\n\n"
        "def run_pipeline(payloads: dict[str, dict[str, Any]]) -> dict[str, ModuleResult]:\n"
        '    """Dispatch each module payload to its registered mod_<name>.process and return {name: ModuleResult}."""\n'
        '    raise NotImplementedError("implement registry.run_pipeline")\n'
    )


def _r1_registry_reference(selected: list[str]) -> str:
    imports = "\n".join(f"import mod_{name}" for name in selected)
    names_tuple = ", ".join(repr(n) for n in selected)
    tuple_expr = f"({names_tuple},)" if len(selected) == 1 else f"({names_tuple})"
    dispatch = "\n".join(f"    {n!r}: mod_{n}.process," for n in selected)
    return (
        '"""R1 pipeline registry."""\n\n'
        "from __future__ import annotations\n\n"
        "from typing import Any\n\n"
        "from contracts import ModuleResult\n"
        f"{imports}\n\n"
        f"REGISTERED_MODULES: tuple[str, ...] = {tuple_expr}\n\n"
        "_DISPATCH = {\n"
        f"{dispatch}\n"
        "}\n\n\n"
        "def run_pipeline(payloads: dict[str, dict[str, Any]]) -> dict[str, ModuleResult]:\n"
        "    results: dict[str, ModuleResult] = {}\n"
        "    for name, payload in payloads.items():\n"
        "        if name not in _DISPATCH:\n"
        '            raise KeyError(f"unknown module: {name}")\n'
        "        results[name] = _DISPATCH[name](payload)\n"
        "    return results\n"
    )


def _r1_oracle_tests(selected: list[str], params_by_mod: dict[str, dict[str, Any]]) -> str:
    lines = [
        "import unittest",
        "from contracts import ModuleResult",
        "import registry",
    ]
    for name in selected:
        lines.append(f"import mod_{name}")
    lines.extend([
        "",
        "class TestR1ParallelSuite(unittest.TestCase):",
        "    def test_registry_modules(self):",
        f"        self.assertEqual(tuple(registry.REGISTERED_MODULES), {tuple(selected)!r})",
        "",
    ])
    pipeline_payloads: dict[str, Any] = {}
    if "rle" in selected:
        mr = int(params_by_mod["rle"]["MAX_RUN"])
        sample = "a" * (mr + 2) + "bb"
        expected_enc = [["a", mr], ["a", 2], ["b", 2]]
        pipeline_payloads["rle"] = {"op": "encode", "data": sample}
        lines.extend([
            "    def test_rle_roundtrip_and_max_run(self):",
            f"        res = mod_rle.process({{'op': 'encode', 'data': {sample!r}}})",
            "        self.assertTrue(res.ok)",
            f"        self.assertEqual(res.output, {expected_enc!r})",
            "        dec = mod_rle.process({'op': 'decode', 'data': res.output})",
            "        self.assertTrue(dec.ok)",
            f"        self.assertEqual(dec.output, {sample!r})",
            "",
        ])
    if "intervals" in selected:
        gt = int(params_by_mod["intervals"]["GAP_TOLERANCE"])
        raw = [[1, 3], [3 + gt, 6], [3 + gt + 5, 10], [10, 12]]
        expected = [[1, 6], [3 + gt + 5, 12]]
        pipeline_payloads["intervals"] = {"intervals": raw}
        lines.extend([
            "    def test_intervals_merge(self):",
            f"        res = mod_intervals.process({{'intervals': {raw!r}}})",
            "        self.assertTrue(res.ok)",
            f"        self.assertEqual(res.output, {expected!r})",
            "",
        ])
    if "stream" in selected:
        cf = bool(params_by_mod["stream"]["CASE_FOLD"])
        toks = [" Alpha ", "alpha", "Beta", "", "ALPHA", "beta "]
        expected = ["alpha", "beta"] if cf else ["Alpha", "alpha", "Beta", "ALPHA", "beta"]
        pipeline_payloads["stream"] = {"tokens": toks}
        lines.extend([
            "    def test_stream_dedup(self):",
            f"        res = mod_stream.process({{'tokens': {toks!r}}})",
            "        self.assertTrue(res.ok)",
            f"        self.assertEqual(res.output, {expected!r})",
            "",
        ])
    if "ratelimit" in selected:
        cap = int(params_by_mod["ratelimit"]["CAPACITY"])
        refill = float(params_by_mod["ratelimit"]["REFILL_PER_SEC"])
        ts = [0.0] * (cap + 1) + [1.0 / refill]
        expected_allowed = [True] * cap + [False, True]
        pipeline_payloads["ratelimit"] = {"timestamps": ts}
        lines.extend([
            "    def test_ratelimit_bucket(self):",
            f"        res = mod_ratelimit.process({{'timestamps': {ts!r}}})",
            "        self.assertTrue(res.ok)",
            f"        self.assertEqual(res.output['allowed'], {expected_allowed!r})",
            "",
        ])
    if "schema" in selected:
        strict = bool(params_by_mod["schema"]["STRICT_EXTRA"])
        pipeline_payloads["schema"] = {
            "data": {"id": "7", "score": "3.5", "ok": "true"},
            "schema": {"id": "int", "score": "float", "ok": "bool"},
        }
        lines.extend([
            "    def test_schema_coerce_and_strict(self):",
            "        res = mod_schema.process({'data': {'id': '7', 'score': '3.5', 'ok': 'true'}, 'schema': {'id': 'int', 'score': 'float', 'ok': 'bool'}})",
            "        self.assertTrue(res.ok)",
            "        self.assertEqual(res.output, {'id': 7, 'score': 3.5, 'ok': True})",
            "        extra = mod_schema.process({'data': {'id': '1', 'x': 9}, 'schema': {'id': 'int'}})",
            f"        self.assertEqual(extra.ok, {not strict!r})",
            "",
        ])
    if "depgraph" in selected:
        deps = {"c": ["b", "a"], "b": ["a"], "a": [], "d": []}
        pipeline_payloads["depgraph"] = {"deps": deps}
        lines.extend([
            "    def test_depgraph_topo_and_cycle(self):",
            f"        res = mod_depgraph.process({{'deps': {deps!r}}})",
            "        self.assertTrue(res.ok)",
            "        self.assertEqual(res.output, ['a', 'b', 'c', 'd'])",
            "        cyc = mod_depgraph.process({'deps': {'a': ['b'], 'b': ['a']}})",
            "        self.assertFalse(cyc.ok)",
            "",
        ])
    if "rules" in selected:
        th = int(params_by_mod["rules"]["THRESHOLD"])
        rules_list = [
            {"id": "r1", "field": "tier", "op": "eq", "value": "gold", "weight": th - 1},
            {"id": "r2", "field": "age", "op": "gte", "value": 10, "weight": 2},
            {"id": "r3", "field": "flag", "op": "eq", "value": True, "weight": 5},
        ]
        pipeline_payloads["rules"] = {"facts": {"tier": "gold", "age": 10, "flag": False}, "rules": rules_list}
        lines.extend([
            "    def test_rules_eval(self):",
            f"        res = mod_rules.process({{'facts': {{'tier': 'gold', 'age': 10, 'flag': False}}, 'rules': {rules_list!r}}})",
            "        self.assertTrue(res.ok)",
            f"        self.assertEqual(res.output, {{'score': {th + 1}, 'matched': ['r1', 'r2'], 'passed': True}})",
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
