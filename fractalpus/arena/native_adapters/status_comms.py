"""Native Pareto oracle adapter for status_reader and Comms v2 primitives.

Covers valid status_view.v1 snapshots, corrupt MISSION.json negative testing,
CommsEnvelopeV1 secret redaction, and directory/inbox/coalescer idempotency.
Pure Python 3.10+ stdlib only.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from typing import Any

from fractalpus.arena.native_adapters import (
    GateThresholds,
    NormalizedOutcome,
    ParityVector,
    register_native_adapter,
)

__all__ = (
    "StatusCommsAdapter",
    "build_status_comms_vectors",
)

_VOLATILE_KEYS = frozenset({
    "read_ms",
    "elapsed_ms",
    "generated_utc",
    "timestamp_utc",
    "envelope_id",
    "recorded_at_utc",
    "spooled_at_utc",
    "updated_at_utc",
    "last_flushed_at_utc",
})

_COMMS_ENVELOPE_PROBE = (
    "import json\n"
    "from fractalpus.comms.envelope import EnvelopeKind, make_envelope\n"
    "api_tok = 'sk-' + 'proj-' + 'UnitTestSecretToken123456'\n"
    "gh_tok = 'gh' + 'p_' + 'AbCdEfGhIjKlMnOpQrStUvWx1234'\n"
    "msg = f'leak {api_tok} and {gh_tok}'\n"
    "payload = {'api_key': api_tok, 'note': gh_tok}\n"
    "e1 = make_envelope('@l0', EnvelopeKind.BLOCKED, message=msg, payload=payload, sender_cid='c-1')\n"
    "e2 = make_envelope('@l0', EnvelopeKind.BLOCKED, message=msg, payload=payload, sender_cid='c-1')\n"
    "d1 = e1.to_dict()\n"
    "d2 = e2.to_dict()\n"
    "leaked = (api_tok in json.dumps(d1)) or (gh_tok in json.dumps(d1))\n"
    "out = {\n"
    "  'mode': 'comms_envelope',\n"
    "  'kind': d1['kind'],\n"
    "  'priority': d1['priority'],\n"
    "  'idempotency_key': d1['idempotency_key'],\n"
    "  'idempotent_match': d1['idempotency_key'] == d2['idempotency_key'],\n"
    "  'redacted': not leaked,\n"
    "  'envelope_id': d1['envelope_id'],\n"
    "  'timestamp_utc': d1['timestamp_utc'],\n"
    "}\n"
    "print(json.dumps(out, sort_keys=True))\n"
)

_COMMS_DIRECTORY_PROBE = (
    "import json, sys\n"
    "from pathlib import Path\n"
    "from fractalpus.comms.envelope import EnvelopeKind, make_envelope\n"
    "from fractalpus.comms.directory import register_entry, resolve_address, spool_to_inbox, drain_inbox\n"
    "from fractalpus.comms.coalescer import DigestCoalescer\n"
    "ops = Path(sys.argv[1]) / '.ops'\n"
    "register_entry('@l0', 'cid-l0-001', role='l0', level='L0', ops_dir=ops)\n"
    "register_entry('@lane:alpha', 'cid-alpha-001', slot='alpha', role='worker', ops_dir=ops)\n"
    "resolved = [r['conversation_id'] for r in resolve_address('@lane:alpha', ops_dir=ops)]\n"
    "gh_tok = 'gh' + 'p_' + 'DirProbeSecretToken987654321'\n"
    "env = make_envelope('@lane:alpha', EnvelopeKind.PROGRESS, message=f'tick {gh_tok}', sender_cid='cid-l0-001')\n"
    "s1 = spool_to_inbox('@lane:alpha', env, ops_dir=ops)\n"
    "s2 = spool_to_inbox('@lane:alpha', env, ops_dir=ops)\n"
    "drained = drain_inbox('@lane:alpha', ops_dir=ops)\n"
    "coal = DigestCoalescer(ops_dir=ops, mirror_blackboard=False)\n"
    "c1 = coal.append(env)\n"
    "c2 = coal.append(env)\n"
    "flushed = coal.flush(reason='wave_done', sender_cid='cid-l0-001')\n"
    "fd = flushed.to_dict() if flushed is not None else {}\n"
    "out = {\n"
    "  'mode': 'comms_directory_coalescer',\n"
    "  'resolved_cids': resolved,\n"
    "  'spool_first_duplicate': bool(s1['duplicate']),\n"
    "  'spool_second_duplicate': bool(s2['duplicate']),\n"
    "  'drained_count': len(drained),\n"
    "  'coalesce_first_duplicate': bool(c1['duplicate']),\n"
    "  'coalesce_second_duplicate': bool(c2['duplicate']),\n"
    "  'pending_count': int(c2['pending_count']),\n"
    "  'flushed_kind': fd.get('kind'),\n"
    "  'flushed_count': (fd.get('payload') or {}).get('count'),\n"
    "  'idempotency_key': env.idempotency_key,\n"
    "  'kind': env.kind.value,\n"
    "  'priority': env.priority.value,\n"
    "  'redacted': gh_tok not in json.dumps(fd),\n"
    "  'envelope_id': fd.get('envelope_id', ''),\n"
    "  'timestamp_utc': fd.get('timestamp_utc', ''),\n"
    "}\n"
    "print(json.dumps(out, sort_keys=True))\n"
)


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def _write_json(path: Path, data: Any) -> None:
    _write_text(path, json.dumps(data, indent=2, sort_keys=True) + "\n")


def _replace_workdir_prefix(value: Any, prefixes: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        text = value
        for prefix in prefixes:
            if prefix and prefix in text:
                text = text.replace(prefix, "<WORKDIR>")
        return text
    if isinstance(value, list):
        return [_replace_workdir_prefix(item, prefixes) for item in value]
    if isinstance(value, dict):
        return {k: _replace_workdir_prefix(v, prefixes) for k, v in value.items()}
    return value


def _strip_volatile(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            k: _strip_volatile(v)
            for k, v in obj.items()
            if k not in _VOLATILE_KEYS
        }
    if isinstance(obj, list):
        return [_strip_volatile(item) for item in obj]
    return obj


def _workdir_prefixes(workdir: Path) -> tuple[str, ...]:
    raw = str(workdir)
    resolved = str(workdir.resolve())
    candidates = [raw, resolved, raw.replace("\\", "/"), resolved.replace("\\", "/")]
    seen: set[str] = set()
    ordered: list[str] = []
    for item in sorted(candidates, key=len, reverse=True):
        if item and item not in seen:
            seen.add(item)
            ordered.append(item)
    return tuple(ordered)


def _prepare_status_valid(workdir: Path) -> None:
    ops = workdir / ".ops"
    shifts = ops / "shifts"
    _write_json(
        ops / "MISSION.json",
        {
            "title": "Pareto Oracle Fixture",
            "state": "active",
            "objective": "Verify status_reader parity",
        },
    )
    _write_text(ops / "CURRENT.md", "# Active Mission\nDeterministic fixture.\n")
    _write_json(ops / "fractalpus.json", {"project": "fixture"})
    _write_json(
        shifts / "lane_alpha.json",
        {
            "lane": "alpha",
            "status": "done",
            "model": "fixture-worker",
            "cost_usd": 0.25,
            "summary": "Completed alpha slice",
            "timestamp_utc": "2026-01-01T00:00:00Z",
        },
    )
    _write_json(
        shifts / "lane_beta.json",
        {
            "lane": "beta",
            "status": "active",
            "model": "fixture-worker",
            "cost_usd": None,
            "summary": "Running beta slice",
            "timestamp_utc": "2026-01-01T00:01:00Z",
        },
    )


def _prepare_status_corrupt(workdir: Path) -> None:
    ops = workdir / ".ops"
    (ops / "shifts").mkdir(parents=True, exist_ok=True)
    _write_text(ops / "MISSION.json", "{corrupt json\n")


def _extract_status_verdict(cleaned: dict[str, Any], exit_code: int) -> dict[str, Any]:
    return {
        "exit_code": exit_code,
        "schema_version": cleaned.get("schema_version"),
        "mission": cleaned.get("mission"),
        "progress": cleaned.get("progress"),
        "lanes": cleaned.get("lanes"),
        "blockers": cleaned.get("blockers"),
    }


def _extract_comms_verdict(cleaned: dict[str, Any], exit_code: int) -> dict[str, Any]:
    keys = (
        "mode",
        "kind",
        "priority",
        "idempotency_key",
        "idempotent_match",
        "redacted",
        "resolved_cids",
        "spool_first_duplicate",
        "spool_second_duplicate",
        "drained_count",
        "coalesce_first_duplicate",
        "coalesce_second_duplicate",
        "pending_count",
        "flushed_kind",
        "flushed_count",
    )
    verdict: dict[str, Any] = {"exit_code": exit_code}
    for key in keys:
        if key in cleaned:
            verdict[key] = cleaned[key]
    return verdict


def build_status_comms_vectors() -> tuple[ParityVector, ...]:
    """Return the deterministic status_comms parity vector suite."""
    return (
        ParityVector(
            vector_id="status_valid_snapshot",
            category="status",
            fixture_spec={"kind": "status_valid"},
            expected_exit_code=0,
        ),
        ParityVector(
            vector_id="status_corrupt_mission",
            category="status",
            fixture_spec={"kind": "status_corrupt"},
            expected_exit_code=1,
        ),
        ParityVector(
            vector_id="comms_envelope_redaction",
            category="comms",
            fixture_spec={"kind": "comms_envelope"},
            expected_exit_code=0,
        ),
        ParityVector(
            vector_id="comms_directory_inbox_coalescer",
            category="comms",
            fixture_spec={"kind": "comms_directory"},
            expected_exit_code=0,
        ),
    )


def _decode_stream(data: bytes | str | None) -> str:
    if data is None:
        return ""
    if isinstance(data, (bytes, bytearray)):
        return data.decode("utf-8", errors="replace")
    return str(data)


def _parse_json_object(raw_out: str, raw_err: str, exit_code: int) -> tuple[dict[str, Any] | None, NormalizedOutcome | None]:
    try:
        parsed = json.loads(raw_out)
    except json.JSONDecodeError as exc:
        return None, NormalizedOutcome(
            exit_code=exit_code,
            verdict=None,
            ok=False,
            error=f"invalid_json:{exc.msg}",
            raw_stdout_excerpt=raw_out[:400],
            raw_stderr_excerpt=raw_err[:400],
        )
    if not isinstance(parsed, dict):
        return None, NormalizedOutcome(
            exit_code=exit_code,
            verdict=None,
            ok=False,
            error="json_root_not_object",
            raw_stdout_excerpt=raw_out[:400],
            raw_stderr_excerpt=raw_err[:400],
        )
    return parsed, None


def _status_cli_args(workdir: Path) -> list[str]:
    return [
        "--json",
        "--repo",
        str(workdir),
        "--shifts-dir",
        str(workdir / ".ops" / "shifts"),
    ]


class StatusCommsAdapter:
    """Native Pareto oracle adapter for ``status_reader`` and ``fractalpus.comms``."""

    name = "status_comms"
    thresholds = GateThresholds(
        min_speedup_vs_baseline=None,
        min_parity_rate=1.0,
        warmup_runs=1,
        measured_runs=1,
    )

    def load_vectors(self, repo_root: Path) -> tuple[ParityVector, ...]:
        """Return deterministic status_reader and comms parity vectors."""
        del repo_root
        return build_status_comms_vectors()

    def prepare_workdir(self, workdir: Path, vector: ParityVector, repo_root: Path) -> None:
        """Populate an isolated workdir fixture for ``vector``."""
        del repo_root
        kind = str(vector.fixture_spec.get("kind") or "")
        if kind == "status_valid":
            _prepare_status_valid(workdir)
        elif kind == "status_corrupt":
            _prepare_status_corrupt(workdir)
        else:
            (workdir / ".ops" / "shifts").mkdir(parents=True, exist_ok=True)

    def build_baseline_cmd(
        self, repo_root: Path, workdir: Path, vector: ParityVector
    ) -> list[str]:
        """Build the Python baseline command for ``vector``."""
        del repo_root
        if vector.category == "status":
            return [sys.executable, "-B", "-m", "fractalpus.status_reader", *_status_cli_args(workdir)]
        kind = str(vector.fixture_spec.get("kind") or "")
        script = _COMMS_ENVELOPE_PROBE if kind == "comms_envelope" else _COMMS_DIRECTORY_PROBE
        return [sys.executable, "-B", "-c", script, str(workdir)]

    def build_candidate_cmd(
        self, candidate_exe: Path | str, workdir: Path, vector: ParityVector
    ) -> list[str]:
        """Build the candidate executable command for ``vector``."""
        exe_str = str(candidate_exe)
        prefix = [sys.executable, "-B", exe_str] if exe_str.endswith(".py") else [exe_str]
        if vector.category == "status":
            return [*prefix, *_status_cli_args(workdir), *vector.args]
        return [
            *prefix,
            "--mode",
            str(vector.fixture_spec.get("kind") or "comms"),
            "--repo",
            str(workdir),
            *vector.args,
        ]

    def normalize(
        self,
        exit_code: int,
        stdout: bytes | str,
        stderr: bytes | str,
        vector: ParityVector,
        workdir: Path,
    ) -> NormalizedOutcome:
        """Normalize status/comms JSON output by stripping volatile fields."""
        raw_out = _decode_stream(stdout)
        raw_err = _decode_stream(stderr)
        parsed, failure = _parse_json_object(raw_out, raw_err, exit_code)
        if failure is not None or parsed is None:
            return failure  # type: ignore[return-value]
        cleaned = _strip_volatile(_replace_workdir_prefix(parsed, _workdir_prefixes(workdir)))
        if vector.category == "status":
            verdict = _extract_status_verdict(cleaned, exit_code)
        else:
            verdict = _extract_comms_verdict(cleaned, exit_code)
        expected = vector.expected_exit_code
        ok = True if expected is None else (exit_code == expected)
        err = None if ok else f"exit_code_mismatch:{exit_code}!={expected}"
        return NormalizedOutcome(
            exit_code=exit_code,
            verdict=verdict,
            ok=ok,
            error=err,
            raw_stdout_excerpt=raw_out[:400],
            raw_stderr_excerpt=raw_err[:400],
        )


register_native_adapter(StatusCommsAdapter())
