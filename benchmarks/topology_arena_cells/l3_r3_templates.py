"""L3 Regime R3 edge-case synthesis files and oracle tests."""

from __future__ import annotations

import textwrap


def _r3_files(edge_bugs: set[str], threshold: int, inclusive: bool) -> dict[str, str]:
    spec_types_py = textwrap.dedent('''\
        """R3 resolution pipeline data types."""

        from __future__ import annotations

        from dataclasses import dataclass, field


        @dataclass
        class Record:
            record_id: str
            score: int | float | None
            priority: int = 0
            version: int = 1


        @dataclass
        class ResolutionResult:
            accepted: list[Record] = field(default_factory=list)
            rejected: list[Record] = field(default_factory=list)
            totals: dict[str, float] = field(default_factory=dict)
            version: int = 0
    ''')

    null_line = (
        "        score = 0 if record.score is None else record.score"
        if "null_vs_zero_coercion" in edge_bugs
        else "        if record.score is None:\n            return False\n        score = record.score"
    )
    cmp_line = (
        "        ok = (score > self.threshold) if self.inclusive else (score >= self.threshold)"
        if "boundary_inclusive_exclusive" in edge_bugs
        else "        ok = (score >= self.threshold) if self.inclusive else (score > self.threshold)"
    )
    cache_check = (
        "        if record.record_id in self._cache:\n            return self._cache[record.record_id][1]"
        if "stale_cache_invalidation" in edge_bugs
        else (
            "        cached = self._cache.get(record.record_id)\n"
            "        if cached is not None and cached[0] == record.version:\n"
            "            return cached[1]"
        )
    )
    resolver_py = (
        '"""R3 record resolver with threshold and versioned cache."""\n\n'
        "from __future__ import annotations\n\n"
        "from spec_types import Record\n\n"
        f"THRESHOLD = {threshold!r}\n"
        f"INCLUSIVE = {inclusive!r}\n\n\n"
        "class Resolver:\n"
        "    def __init__(self, threshold: float = THRESHOLD, inclusive: bool = INCLUSIVE) -> None:\n"
        "        self.threshold = float(threshold)\n"
        "        self.inclusive = bool(inclusive)\n"
        "        self._cache: dict[str, tuple[int, bool]] = {}\n\n"
        "    def classify(self, record: Record) -> bool:\n"
        f"{cache_check}\n"
        f"{null_line}\n"
        f"{cmp_line}\n"
        "        self._cache[record.record_id] = (record.version, ok)\n"
        "        return ok\n\n"
        "    def snapshot_cache(self) -> dict[str, tuple[int, bool]]:\n"
        "        return dict(self._cache)\n\n"
        "    def restore_cache(self, snap: dict[str, tuple[int, bool]]) -> None:\n"
        "        self._cache = dict(snap)\n"
    )

    if "duplicate_id_idempotency" in edge_bugs:
        dedup_block = "        deduped = list(records)"
    else:
        dedup_block = textwrap.dedent("""\
        by_id: dict[str, Record] = {}
        for rec in records:
            prev = by_id.get(rec.record_id)
            if prev is None or rec.version > prev.version:
                by_id[rec.record_id] = rec
        deduped = list(by_id.values())""").replace("\n", "\n        ")
        dedup_block = "        " + dedup_block

    if "tie_break_stability" in edge_bugs:
        sort_line = "        accepted.sort(key=lambda r: (r.record_id,))"
    else:
        sort_line = "        accepted.sort(key=lambda r: (-(r.score if r.score is not None else 0), -r.priority, r.record_id))"

    if "partial_failure_rollback" in edge_bugs:
        rollback_head = ""
        rollback_check = ""
        rollback_foot = ""
    else:
        rollback_head = (
            "        cache_snap = self.resolver.snapshot_cache()\n"
            "        totals_snap = dict(self._totals)\n"
            "        version_snap = self._version\n"
        )
        rollback_check = (
            "                if rec.score is not None and rec.score < 0:\n"
            "                    raise ValueError(f'negative score for {rec.record_id}')\n"
        )
        rollback_foot = (
            "        except Exception:\n"
            "            self.resolver.restore_cache(cache_snap)\n"
            "            self._totals = totals_snap\n"
            "            self._version = version_snap\n"
            "            raise\n"
        )

    if "partial_failure_rollback" in edge_bugs:
        run_body = (
            f"{dedup_block}\n"
            "        accepted: list[Record] = []\n"
            "        rejected: list[Record] = []\n"
            "        for rec in deduped:\n"
            "            if rec.score is not None and rec.score < 0:\n"
            "                raise ValueError(f'negative score for {rec.record_id}')\n"
            "            if self.resolver.classify(rec):\n"
            "                accepted.append(rec)\n"
            "                self._totals[rec.record_id] = float(rec.score or 0.0)\n"
            "            else:\n"
            "                rejected.append(rec)\n"
            f"{sort_line}\n"
            "        self._version += 1\n"
            "        return ResolutionResult(accepted=accepted, rejected=rejected, totals=dict(self._totals), version=self._version)"
        )
    else:
        run_body = (
            f"{rollback_head}"
            "        try:\n"
            f"{textwrap.indent(dedup_block, '    ')}\n"
            "            accepted: list[Record] = []\n"
            "            rejected: list[Record] = []\n"
            "            for rec in deduped:\n"
            f"{rollback_check}"
            "                if self.resolver.classify(rec):\n"
            "                    accepted.append(rec)\n"
            "                    self._totals[rec.record_id] = float(rec.score or 0.0)\n"
            "                else:\n"
            "                    rejected.append(rec)\n"
            f"{textwrap.indent(sort_line, '    ')}\n"
            "            self._version += 1\n"
            "            return ResolutionResult(accepted=accepted, rejected=rejected, totals=dict(self._totals), version=self._version)\n"
            f"{rollback_foot}"
        )

    pipeline_py = (
        '"""R3 resolution pipeline."""\n\n'
        "from __future__ import annotations\n\n"
        "from typing import Sequence\n\n"
        "from resolver import Resolver\n"
        "from spec_types import Record, ResolutionResult\n\n\n"
        "class ResolutionPipeline:\n"
        "    def __init__(self, resolver: Resolver) -> None:\n"
        "        self.resolver = resolver\n"
        "        self._totals: dict[str, float] = {}\n"
        "        self._version: int = 0\n\n"
        "    def run_batch(self, records: Sequence[Record], transactional: bool = False) -> ResolutionResult:\n"
        f"{run_body}\n"
    )

    return {
        "spec_types.py": spec_types_py,
        "resolver.py": resolver_py,
        "pipeline.py": pipeline_py,
    }


def _r3_oracle_tests(selected_edges: list[str], threshold: int, inclusive: bool) -> str:
    above = threshold + 5
    below = max(1, threshold - 2)
    lines = [
        "import unittest",
        "from spec_types import Record",
        "from resolver import Resolver",
        "from pipeline import ResolutionPipeline",
        "",
        "",
        "class TestR3AdversarialSuite(unittest.TestCase):",
        "    def _make(self):",
        f"        return ResolutionPipeline(Resolver(threshold={threshold}, inclusive={inclusive!r}))",
        "",
        "    def test_happy_path(self):",
        "        pipe = self._make()",
        f"        res = pipe.run_batch([Record('a', {above}, priority=1, version=1), Record('b', {below}, priority=1, version=1)])",
        "        self.assertEqual([r.record_id for r in res.accepted], ['a'])",
        "        self.assertEqual([r.record_id for r in res.rejected], ['b'])",
        "",
    ]
    if "null_vs_zero_coercion" in selected_edges:
        lines.extend([
            "    def test_null_vs_zero_coercion(self):",
            "        zero_pipe = ResolutionPipeline(Resolver(threshold=0, inclusive=True))",
            "        res = zero_pipe.run_batch([Record('n', None, priority=1, version=1), Record('z', 0, priority=1, version=1)])",
            "        self.assertEqual([r.record_id for r in res.accepted], ['z'])",
            "        self.assertEqual([r.record_id for r in res.rejected], ['n'])",
            "",
        ])
    if "tie_break_stability" in selected_edges:
        lines.extend([
            "    def test_tie_break_stability(self):",
            "        pipe = self._make()",
            "        recs = [",
            f"            Record('a', {above}, priority=1, version=1),",
            f"            Record('c', {above}, priority=5, version=1),",
            f"            Record('b', {above}, priority=5, version=1),",
            f"            Record('d', {above + 2}, priority=0, version=1),",
            "        ]",
            "        res = pipe.run_batch(recs)",
            "        self.assertEqual([r.record_id for r in res.accepted], ['d', 'b', 'c', 'a'])",
            "",
        ])
    if "boundary_inclusive_exclusive" in selected_edges:
        expected_ids = "['eq']" if inclusive else "[]"
        lines.extend([
            "    def test_boundary_inclusive_exclusive(self):",
            "        pipe = self._make()",
            f"        res = pipe.run_batch([Record('eq', {threshold}, priority=1, version=1)])",
            f"        self.assertEqual([r.record_id for r in res.accepted], {expected_ids})",
            "",
        ])
    if "stale_cache_invalidation" in selected_edges:
        lines.extend([
            "    def test_stale_cache_invalidation(self):",
            "        pipe = self._make()",
            f"        res1 = pipe.run_batch([Record('x', {above}, priority=1, version=1)])",
            "        self.assertEqual([r.record_id for r in res1.accepted], ['x'])",
            f"        res2 = pipe.run_batch([Record('x', {below}, priority=1, version=2)])",
            "        self.assertEqual([r.record_id for r in res2.accepted], [])",
            "        self.assertEqual([r.record_id for r in res2.rejected], ['x'])",
            "",
        ])
    if "duplicate_id_idempotency" in selected_edges:
        lines.extend([
            "    def test_duplicate_id_idempotency(self):",
            "        pipe = self._make()",
            "        recs = [",
            f"            Record('dup', {above}, priority=1, version=1),",
            f"            Record('dup', {above + 3}, priority=2, version=2),",
            f"            Record('dup', {above + 1}, priority=9, version=2),",
            "        ]",
            "        res = pipe.run_batch(recs)",
            "        self.assertEqual(len(res.accepted), 1)",
            f"        self.assertEqual(res.accepted[0].score, {above + 3})",
            "",
        ])
    if "partial_failure_rollback" in selected_edges:
        lines.extend([
            "    def test_partial_failure_rollback(self):",
            "        pipe = self._make()",
            f"        ok = pipe.run_batch([Record('base', {above}, priority=1, version=1)], transactional=True)",
            "        self.assertEqual(ok.version, 1)",
            "        with self.assertRaises(ValueError):",
            f"            pipe.run_batch([Record('good', {above}, priority=1, version=1), Record('bad', -5, priority=1, version=1)], transactional=True)",
            "        self.assertEqual(pipe._version, 1)",
            "        self.assertEqual(list(pipe._totals.keys()), ['base'])",
            "        self.assertNotIn('good', pipe.resolver._cache)",
            "",
        ])
    lines.extend([
        "if __name__ == '__main__':",
        "    unittest.main()",
        "",
    ])
    return "\n".join(lines)
