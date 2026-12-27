"""E2E behavioral tests for Rev 49 Octopus-3 runner & Living MCP tools.

Covers:
1. Zero import-time side effects on ``fractalpus.mcp_server.tools._TOOL_REGISTRY``,
   idempotent registration, and clean unregistration.
2. Full 8-organ + ``anti_sandbag_auditor`` E2E run via ``OctopusReflexRunner``.
3. Real ``MCPServer`` ``tools/list`` and ``tools/call`` for ``octopus_quality_reflex``
   (``fast``, ``proof``, and ``full`` modes).
4. Real ``MCPServer`` ``tools/call`` for ``octopus_verify_proof_capsule``
   (valid file/payload, 1-byte tamper, path traversal, missing inputs).
5. Real ``MCPServer`` ``tools/call`` for ``octopus_causal_replay``
   (bundle creation, schema, ledger verification, missing ``failure_source``).
6. Lazy package exports from ``fractalpus.octopus_reflexes``.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.mcp_server.octopus_quality_tools import (
    OCTOPUS_QUALITY_TOOL_SPECS,
    call_octopus_quality_tool,
    get_octopus_quality_tool,
    list_octopus_quality_tools,
    register_octopus_quality_tools,
    unregister_octopus_quality_tools,
)
from fractalpus.mcp_server.server import MCPServer
from fractalpus.mcp_server.tools import MCPToolError, _TOOL_REGISTRY
from fractalpus.octopus_reflexes.ledger import summarize_organ_ledger

EXPECTED_TOOL_NAMES = (
    "octopus_causal_replay",
    "octopus_quality_reflex",
    "octopus_verify_proof_capsule",
)

CORE_8_ORGANS = (
    "elegance_gate",
    "oss_shield",
    "conformal_gate",
    "holdout_gate",
    "eval_firewall",
    "proof_verifier",
    "proof_carrying_capsules",
    "causal_replay",
)

ALL_9_ORGANS = CORE_8_ORGANS + ("anti_sandbag_auditor",)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _make_synthetic_github_token() -> str:
    """Dynamically construct a synthetic secret token so hygiene scans stay clean."""
    return "ghp" + "_" + ("a1B2c3" * 6)


def _make_bloated_python_source() -> str:
    """Construct a real Python file with deep nesting and >120 line function body."""
    lines = [
        "def overly_nested_handler(items):",
        "    total = 0",
        "    for item in items:",
        "        if item is not None:",
        "            for key, value in item.items():",
        "                if isinstance(value, int):",
        "                    if value > 0:",
        "                        if key.startswith('x'):",
        "                            if value % 2 == 0:",
        "                                total += value",
        "                            else:",
        "                                total += value - 1",
    ]
    for idx in range(110):
        lines.append(f"    total += {idx % 3}")
    lines.append("    return total")
    return "\n".join(lines) + "\n"


def _parse_mcp_call_result(response: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    assert response.get("jsonrpc") == "2.0"
    assert "result" in response, f"Unexpected JSON-RPC error: {response}"
    result = response["result"]
    is_error = bool(result.get("isError", False))
    content = result.get("content", [])
    assert isinstance(content, list) and len(content) >= 1
    payload = json.loads(content[0]["text"])
    assert isinstance(payload, dict)
    return is_error, payload


@pytest.fixture
def registered_mcp_tools() -> Any:
    """Register octopus quality MCP tools for the test and always clean up."""
    registered = register_octopus_quality_tools()
    try:
        yield registered
    finally:
        unregister_octopus_quality_tools()


def test_zero_import_time_side_effects_and_idempotent_registration() -> None:
    """Importing octopus_quality_tools in a fresh interpreter must not mutate _TOOL_REGISTRY."""
    script = (
        "import json; "
        "from fractalpus.mcp_server import tools, octopus_quality_tools; "
        "present = sorted(name for name in ("
        + ", ".join(repr(n) for n in EXPECTED_TOOL_NAMES)
        + ") if name in tools._TOOL_REGISTRY); "
        "print(json.dumps({'present': present, 'specs': [s.name for s in octopus_quality_tools.OCTOPUS_QUALITY_TOOL_SPECS]}))"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", script],
        cwd=str(_repo_root()),
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout.strip())
    assert data["present"] == []
    assert sorted(data["specs"]) == sorted(EXPECTED_TOOL_NAMES)

    # Spec inspection helpers
    listed = list_octopus_quality_tools()
    assert [item["name"] for item in listed] == sorted(EXPECTED_TOOL_NAMES)
    assert len(OCTOPUS_QUALITY_TOOL_SPECS) == 3
    for name in EXPECTED_TOOL_NAMES:
        assert get_octopus_quality_tool(name) is not None
    assert get_octopus_quality_tool("nonexistent_octopus_tool") is None

    # Idempotent register & clean unregister
    unregister_octopus_quality_tools()
    try:
        first = register_octopus_quality_tools()
        second = register_octopus_quality_tools()
        assert first == sorted(EXPECTED_TOOL_NAMES)
        assert second == sorted(EXPECTED_TOOL_NAMES)
        for name in EXPECTED_TOOL_NAMES:
            assert name in _TOOL_REGISTRY

        removed = unregister_octopus_quality_tools()
        assert removed == sorted(EXPECTED_TOOL_NAMES)
        for name in EXPECTED_TOOL_NAMES:
            assert name not in _TOOL_REGISTRY
        assert unregister_octopus_quality_tools() == []
    finally:
        unregister_octopus_quality_tools()


def test_full_8_organ_e2e_runner_emits_real_ledger(tmp_path: Path) -> None:
    """OctopusReflexRunner.run_full_suite exercises all 8 core organs + anti_sandbag_auditor."""
    from fractalpus.octopus_reflexes.runner import CORE_ORGANS, OctopusReflexRunner

    for organ in ALL_9_ORGANS:
        assert organ in CORE_ORGANS

    sample_file = tmp_path / "src" / "clean_mod.py"
    sample_file.parent.mkdir(parents=True, exist_ok=True)
    clean_source = "def add(a: int, b: int) -> int:\n    return a + b\n"
    sample_file.write_text(clean_source, encoding="utf-8")

    diff_text = (
        "diff --git a/src/clean_mod.py b/src/clean_mod.py\n"
        "--- a/src/clean_mod.py\n"
        "+++ b/src/clean_mod.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+def add(a: int, b: int) -> int:\n"
        "+    return a + b\n"
    )

    runner = OctopusReflexRunner(tmp_path)
    result = runner.run_full_suite(
        changed_files=["src/clean_mod.py"],
        diff_text=diff_text,
        file_contents={"src/clean_mod.py": clean_source},
        failure_source="pytest_unit_check",
        failure_stderr="AssertionError: expected 4 got 5 in src/clean_mod.py",
        execution_id="exec-r49-3-full-001",
    )

    assert result["passed"] is True
    assert result["blocked"] is False
    assert result["execution_id"] == "exec-r49-3-full-001"
    assert isinstance(result["elapsed_ms"], (int, float))
    assert result["immune_reflex"] is not None
    assert result["immune_reflex"]["captured"] is True

    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    assert ledger_path.is_file()
    summary = summarize_organ_ledger(ledger_path)
    fast_guard_zero_finding_organs = {"oss_shield", "anti_sandbag_auditor"}
    for organ in ALL_9_ORGANS:
        assert organ in summary, f"Missing ledger entry for {organ}: {summary}"
        assert summary[organ]["invoked"] >= 1
        if organ in fast_guard_zero_finding_organs:
            # Clean source triggers 0 findings on fast guards -> honest effective == 0.
            assert summary[organ]["effective"] == 0
        elif organ == "elegance_gate":
            assert summary[organ]["effective"] >= 0
        else:
            assert summary[organ]["effective"] > 0

    for organ in ALL_9_ORGANS:
        assert organ in result["ledger_summary"]
        assert organ in result["organs_active"]

    # Round-trip JSON safety
    assert json.loads(json.dumps(result))["passed"] is True


def test_mcp_octopus_quality_reflex_modes(tmp_path: Path, registered_mcp_tools: Any) -> None:
    """Real MCPServer tools/list and tools/call for fast, proof, and full modes."""
    server = MCPServer(repo_root=tmp_path)

    # tools/list exposes all 3 tools
    list_resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert list_resp is not None
    tool_names = {t["name"] for t in list_resp["result"]["tools"]}
    for expected in EXPECTED_TOOL_NAMES:
        assert expected in tool_names

    # mode="fast": catches real synthetic oss_shield secret + elegance_gate bloat
    secret_token = _make_synthetic_github_token()
    bloated_src = _make_bloated_python_source()
    fast_diff = (
        "diff --git a/app/leaky_bloat.py b/app/leaky_bloat.py\n"
        "--- /dev/null\n"
        "+++ b/app/leaky_bloat.py\n"
        "@@ -0,0 +1,2 @@\n"
        f"+TOKEN = '{secret_token}'\n"
        "+def noop(): return 1\n"
    )
    fast_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "octopus_quality_reflex",
                "arguments": {
                    "mode": "fast",
                    "changed_files": ["app/leaky_bloat.py"],
                    "diff_text": fast_diff,
                    "file_contents": {"app/leaky_bloat.py": bloated_src},
                },
            },
        }
    )
    assert fast_resp is not None
    is_err, fast_payload = _parse_mcp_call_result(fast_resp)
    assert is_err is False
    assert fast_payload["mode"] == "fast"
    assert fast_payload["blocked"] is True
    assert fast_payload["passed"] is False
    assert len(fast_payload["block_reasons"]) >= 1
    assert len(fast_payload["advisories"]) >= 1

    # mode="proof": catches real eval_firewall contamination (canary + forbidden field)
    canary_value = "CANARY-R49-3-LEAK-TOKEN-98765"
    proof_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "octopus_quality_reflex",
                "arguments": {
                    "mode": "proof",
                    "changed_files": ["src/solution.py"],
                    "diff_text": f"+'witness_solution': '{canary_value}'\n",
                    "holdout_samples": [
                        {
                            "id": "holdout-1",
                            "canary": canary_value,
                            "witness_solution": "secret-witness",
                        }
                    ],
                    "evidence_artifacts": {
                        "note": f"leaked {canary_value}",
                    },
                },
            },
        }
    )
    assert proof_resp is not None
    is_err, proof_payload = _parse_mcp_call_result(proof_resp)
    assert is_err is False
    assert proof_payload["mode"] == "proof"
    assert proof_payload["passed"] is False
    assert proof_payload["eval_firewall"]["passed"] is False

    # mode="full": clean run reports ledger_summary with all 8 core organs + anti_sandbag_auditor
    clean_root = tmp_path / "clean_repo"
    clean_root.mkdir(parents=True, exist_ok=True)
    clean_src = "def square(x: int) -> int:\n    return x * x\n"
    clean_file = clean_root / "src" / "math_util.py"
    clean_file.parent.mkdir(parents=True, exist_ok=True)
    clean_file.write_text(clean_src, encoding="utf-8")

    clean_server = MCPServer(repo_root=clean_root)
    full_resp = clean_server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "octopus_quality_reflex",
                "arguments": {
                    "mode": "full",
                    "changed_files": ["src/math_util.py"],
                    "diff_text": (
                        "diff --git a/src/math_util.py b/src/math_util.py\n"
                        "--- a/src/math_util.py\n"
                        "+++ b/src/math_util.py\n"
                        "@@ -0,0 +1,2 @@\n"
                        "+def square(x: int) -> int:\n"
                        "+    return x * x\n"
                    ),
                    "file_contents": {"src/math_util.py": clean_src},
                    "failure_source": "mcp_full_mode_check",
                    "failure_stderr": "ValueError: sample replay diagnostic",
                },
            },
        }
    )
    assert full_resp is not None
    is_err, full_payload = _parse_mcp_call_result(full_resp)
    assert is_err is False
    assert full_payload["mode"] == "full"
    assert full_payload["passed"] is True
    assert full_payload["blocked"] is False
    ledger_summary = full_payload["ledger_summary"]
    fast_guard_zero_finding_organs = {"oss_shield", "anti_sandbag_auditor"}
    for organ in ALL_9_ORGANS:
        assert organ in ledger_summary
        assert ledger_summary[organ]["invoked"] >= 1
        if organ in fast_guard_zero_finding_organs:
            assert ledger_summary[organ]["effective"] == 0
        elif organ == "elegance_gate":
            assert ledger_summary[organ]["effective"] >= 0
        else:
            assert ledger_summary[organ]["effective"] > 0


def test_mcp_verify_proof_capsule_and_security_guards(
    tmp_path: Path, registered_mcp_tools: Any
) -> None:
    """Verify valid capsule (path & payload), 1-byte tamper rejection, traversal & missing args."""
    from fractalpus.octopus_reflexes.runner import OctopusReflexRunner

    runner = OctopusReflexRunner(tmp_path)
    proof_res = runner.run_pre_pr_proof(
        changed_files=["src/mod.py"],
        diff_text="+def ok() -> bool:\n+    return True\n",
        execution_id="exec-capsule-mint-001",
    )
    assert proof_res.passed is True
    abs_capsule_path = Path(proof_res.capsule_path)
    assert abs_capsule_path.is_file()
    rel_capsule_path = abs_capsule_path.resolve().relative_to(tmp_path.resolve()).as_posix()
    capsule_payload = json.loads(abs_capsule_path.read_text(encoding="utf-8"))

    server = MCPServer(repo_root=tmp_path)

    # Valid via relative capsule_path
    resp_path = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "octopus_verify_proof_capsule",
                "arguments": {
                    "capsule_path": rel_capsule_path,
                    "expected_file_sha256": proof_res.proof_capsule["bundle_file_sha256"],
                },
            },
        }
    )
    assert resp_path is not None
    is_err, verify_path_out = _parse_mcp_call_result(resp_path)
    assert is_err is False
    assert verify_path_out["valid"] is True
    assert verify_path_out["passed"] is True
    mismatched = call_octopus_quality_tool(
        "octopus_verify_proof_capsule",
        {"capsule_path": rel_capsule_path, "expected_file_sha256": "0" * 64},
        repo_root=tmp_path,
    )
    assert mismatched["verified"] is False
    assert "mint_receipt_digest_mismatch" in mismatched["errors"]

    # Valid via inline capsule_payload
    resp_inline = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "octopus_verify_proof_capsule",
                "arguments": {"capsule_payload": capsule_payload},
            },
        }
    )
    assert resp_inline is not None
    is_err, verify_inline_out = _parse_mcp_call_result(resp_inline)
    assert is_err is False
    assert verify_inline_out["valid"] is True
    assert verify_inline_out["passed"] is True

    # Mutate 1 byte in serialized capsule file -> deterministically rejected
    tampered_file = tmp_path / ".ops" / "proof_capsules" / "tampered_capsule.json"
    tampered_obj = json.loads(abs_capsule_path.read_text(encoding="utf-8"))
    tampered_obj["proof_certificate"]["changed_file_count"] = (
        int(tampered_obj["proof_certificate"]["changed_file_count"]) + 1
    )
    tampered_file.write_text(
        json.dumps(tampered_obj, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    tampered_rel = tampered_file.resolve().relative_to(tmp_path.resolve()).as_posix()

    resp_tampered = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "octopus_verify_proof_capsule",
                "arguments": {"capsule_path": tampered_rel},
            },
        }
    )
    assert resp_tampered is not None
    is_err, tampered_out = _parse_mcp_call_result(resp_tampered)
    assert is_err is False
    assert tampered_out["valid"] is False
    assert tampered_out["passed"] is False

    # Path traversal: relative "../../.env"
    resp_trav_rel = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {
                "name": "octopus_verify_proof_capsule",
                "arguments": {"capsule_path": "../../.env"},
            },
        }
    )
    assert resp_trav_rel is not None
    assert resp_trav_rel["result"]["isError"] is True

    # Path traversal: absolute path outside tmp_path
    outside_path = tmp_path.parent / "outside_capsule_escape.json"
    resp_trav_abs = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 14,
            "method": "tools/call",
            "params": {
                "name": "octopus_verify_proof_capsule",
                "arguments": {"capsule_path": str(outside_path)},
            },
        }
    )
    assert resp_trav_abs is not None
    assert resp_trav_abs["result"]["isError"] is True

    # Missing both capsule_path and capsule_payload
    resp_missing = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 15,
            "method": "tools/call",
            "params": {
                "name": "octopus_verify_proof_capsule",
                "arguments": {},
            },
        }
    )
    assert resp_missing is not None
    assert resp_missing["result"]["isError"] is True


def test_mcp_octopus_causal_replay_and_validation(
    tmp_path: Path, registered_mcp_tools: Any
) -> None:
    """Real MCPServer tools/call for octopus_causal_replay creates bundle and validates inputs."""
    server = MCPServer(repo_root=tmp_path)

    resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 20,
            "method": "tools/call",
            "params": {
                "name": "octopus_causal_replay",
                "arguments": {
                    "failure_source": "pytest_r49_3",
                    "command": "pytest tests/test_sample.py",
                    "exit_code": 1,
                    "stderr": "RuntimeError: boom in src/service.py line 42",
                    "changed_files": ["src/service.py"],
                },
            },
        }
    )
    assert resp is not None
    is_err, out = _parse_mcp_call_result(resp)
    assert is_err is False

    for key in (
        "root_cause_summary",
        "replay_id",
        "bundle_dir",
        "bundle_sha256",
        "recommended_actions",
        "reproduced",
        "captured",
        "ledger_events",
        "ledger_summary",
    ):
        assert key in out, f"Missing key {key} in causal replay response"

    assert out["captured"] is True
    bundle_dir = Path(out["bundle_dir"])
    assert bundle_dir.is_dir()
    assert (bundle_dir / "manifest.json").is_file()
    assert (bundle_dir / "causal_chain.json").is_file()
    assert (bundle_dir / "failure_context.json").is_file()
    assert (bundle_dir / "triage_summary.md").is_file()
    expected_parent = (tmp_path / ".ops" / "causal_replays").resolve()
    assert bundle_dir.resolve().parent == expected_parent

    assert out["ledger_summary"]["causal_replay"]["invoked"] >= 1
    assert out["ledger_summary"]["causal_replay"]["effective"] >= 1

    # Missing / empty failure_source -> isError=True
    resp_missing = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 21,
            "method": "tools/call",
            "params": {
                "name": "octopus_causal_replay",
                "arguments": {},
            },
        }
    )
    assert resp_missing is not None
    assert resp_missing["result"]["isError"] is True

    resp_empty = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 22,
            "method": "tools/call",
            "params": {
                "name": "octopus_causal_replay",
                "arguments": {"failure_source": "   "},
            },
        }
    )
    assert resp_empty is not None
    assert resp_empty["result"]["isError"] is True

    # Direct helper call sanity check
    direct_out = call_octopus_quality_tool(
        "octopus_causal_replay",
        {"failure_source": "direct_helper_check", "stderr": "ValueError: bad input"},
        repo_root=tmp_path,
    )
    assert direct_out["captured"] is True


@pytest.mark.parametrize("absolute", [False, True])
@pytest.mark.parametrize("source", ["changed", "contents", "diff", "file", "legacy"])
def test_mcp_rejects_derived_path_escape_before_any_receipts(
    tmp_path: Path, absolute: bool, source: str,
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_bytes(b"outside = 1\n")
    target = str(outside) if absolute else "../outside.py"
    arguments = {
        "changed": {"changed_files": [target]},
        "contents": {"file_contents": {target: "inside = 1"}},
        "diff": {"diff_text": f"--- /dev/null\n+++ b/{target}\n+outside = 1\n"},
        "file": {"evidence_artifacts": {"log": {"path": target}}},
        "legacy": {"evidence_artifacts": {"log": target}},
    }
    with pytest.raises(MCPToolError, match="repository"):
        call_octopus_quality_tool(
            "octopus_quality_reflex",
            {
                "mode": "full",
                "claims": [{"evidence_key": "log", "sha256": hashlib.sha256(outside.read_bytes()).hexdigest()}],
                **arguments[source],
            },
            repo_root=root,
        )
    assert list(root.iterdir()) == []


def test_mcp_inline_evidence_and_file_reference_are_distinct(tmp_path: Path) -> None:
    (tmp_path / "log.txt").write_bytes(b"real log")
    result = call_octopus_quality_tool(
        "octopus_quality_reflex",
        {
            "mode": "proof",
            "claims": [
                {"evidence_key": "text", "sha256": hashlib.sha256(b"log.txt").hexdigest()},
                {"evidence_key": "file", "sha256": hashlib.sha256(b"real log").hexdigest()},
            ],
            "evidence_artifacts": {"text": "log.txt", "file": {"path": "log.txt"}},
        },
        repo_root=tmp_path,
    )
    assert result["proof_verifier"]["passed"] is True


def test_lazy_exports_from_octopus_reflexes() -> None:
    """All runner, proof, immune, and fast symbols are cleanly exported lazily."""
    import fractalpus.octopus_reflexes as reflexes

    required_exports = (
        "OctopusReflexRunner",
        "run_full_reflex_suite",
        "ProofReflexResult",
        "run_pre_pr_proof_reflex",
        "verify_proof_capsule_bundle",
        "ImmuneReflexResult",
        "run_failure_immune_reflex",
        "FastReflexResult",
        "run_fast_edit_reflex",
    )
    for name in required_exports:
        assert name in reflexes.__all__, f"{name} missing from __all__"
        assert getattr(reflexes, name) is not None, f"{name} failed lazy import"
