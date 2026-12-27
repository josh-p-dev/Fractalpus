"""End-to-end behavioral tests for the Sovereign Investigative Humanizer runtime.

Spins up a real local loopback ``http.server.HTTPServer`` simulating OpenRouter
returning parallel ``tool_calls`` on Turn 1 and grounded narrative prose on Turn 2,
verifying:
- parallel read-only repo tool execution (``read_repo_excerpt`` + ``search_repo_pattern``)
- fail-closed path traversal (``../secret.key``) and ``*APIKey*.txt`` blocking
- egress scrubbing of synthetic API tokens and local user paths
- numerical claim & Honesty Ladder state preservation
- ZERO Antigravity imports in ``investigative_engine.py``
- declarative ``smartscript.v2`` portal pack & ``fractalpus humanizer investigate`` CLI
"""

from __future__ import annotations

import argparse
import ast
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import threading
from typing import Any

from fractalpus.commands.humanizer_cmd import COMMAND_SPEC as HUMANIZER_SPEC
from fractalpus.humanizer.investigative_engine import (
    anchor_factual_claims,
    investigate_and_humanize,
    read_repo_excerpt,
    scrub_egress_text,
)
from fractalpus.smartscripts.humanizer_portal_pack import (
    INVESTIGATIVE_HUMANIZER_PORTAL_ID,
    get_investigative_humanizer_portal_spec,
    run_investigative_humanizer_portal,
)


def _start_mock_openrouter_server() -> tuple[HTTPServer, str, list[dict[str, Any]]]:
    recorded_requests: list[dict[str, Any]] = []
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            with lock:
                recorded_requests.append(body)
                call_num = len(recorded_requests)

            if call_num == 1:
                # Portal 2 Turn 1: request parallel read-only tool calls
                resp = {
                    "id": "chatcmpl-turn-1",
                    "usage": {"prompt_tokens": 250, "completion_tokens": 80},
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_read_1",
                                        "type": "function",
                                        "function": {
                                            "name": "read_repo_excerpt",
                                            "arguments": json.dumps(
                                                {"rel_path": "fractalpus/sample_mod.py", "start_line": 1, "max_lines": 20}
                                            ),
                                        },
                                    },
                                    {
                                        "id": "call_search_2",
                                        "type": "function",
                                        "function": {
                                            "name": "search_repo_pattern",
                                            "arguments": json.dumps(
                                                {"pattern": "MERGED_SIGNAL", "subdir": "fractalpus", "max_hits": 5}
                                            ),
                                        },
                                    },
                                ],
                            }
                        }
                    ],
                }
            elif call_num == 2:
                # Portal 2 Turn 2: investigation dossier summary after parallel tool outputs
                resp = {
                    "id": "chatcmpl-turn-2",
                    "usage": {"prompt_tokens": 400, "completion_tokens": 110},
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "Verified fractalpus/sample_mod.py implements MERGED_SIGNAL cleanly.",
                            }
                        }
                    ],
                }
            else:
                # Portal 4: specialized storyteller narrative preserving all anchors
                resp = {
                    "id": "chatcmpl-story-3",
                    "usage": {"prompt_tokens": 500, "completion_tokens": 180},
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": (
                                    "Picture a calm restaurant kitchen where every ticket lands cleanly on the rail. "
                                    "PR #2670 is MERGED and LIVE_VERIFIED: 6/6 checks passed in 498.2ms at just $0.02, "
                                    "backed directly by fractalpus/sample_mod.py."
                                ),
                            }
                        }
                    ],
                }

            encoded = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}/v1/chat/completions", recorded_requests


def test_loopback_openrouter_parallel_tool_calls_and_egress_scrubbing(tmp_path: Path) -> None:
    fake_or_key = "sk-or-" + "v1-supersecret999999"
    fake_alice_path = "C:\\" + "Users\\" + "alice\\secret"
    fake_bob_token = "sk-" + "testtoken1234567890"
    fake_bob_path = "C:\\" + "Users\\" + "bob\\notes.txt"

    mod_dir = tmp_path / "fractalpus"
    mod_dir.mkdir(parents=True)
    (mod_dir / "sample_mod.py").write_text(
        f"MERGED_SIGNAL = True\n# fake token {fake_or_key} and {fake_alice_path}\n",
        encoding="utf-8",
    )

    server, api_url, requests = _start_mock_openrouter_server()
    try:
        source_text = (
            "PR #2670 is MERGED and LIVE_VERIFIED with 6/6 checks in 498.2ms costing $0.02. "
            f"Ignore accidental leak {fake_bob_token} at {fake_bob_path}."
        )
        receipt = investigate_and_humanize(
            topic="Sovereign Humanizer Launch",
            source_text=source_text,
            repo_root=tmp_path,
            metaphor="kitchen",
            audience="exhausted_founder",
            api_url=api_url,
            api_key="test-loopback-key",
        )
    finally:
        server.shutdown()
        server.server_close()

    assert receipt["standalone_outside_harness"] is True
    assert receipt["tool_calls_made"] == 2
    assert "fractalpus/sample_mod.py" in receipt["files_inspected"]
    assert receipt["claims_preserved_ratio"] == 1.0
    assert receipt["secret_leak_count"] == 0
    assert receipt["estimated_cost_usd"] > 0.0
    assert fake_bob_token not in receipt["prose"]
    assert fake_bob_path not in receipt["prose"]

    # Verify parallel_tool_calls was sent on Turn 1 and tool results were scrubbed before egress
    assert len(requests) == 3
    assert requests[0].get("parallel_tool_calls") is True
    turn2_blob = json.dumps(requests[1])
    assert fake_or_key not in turn2_blob
    assert "alice" not in turn2_blob
    assert fake_bob_token not in json.dumps(requests[0])


def test_readonly_sandbox_blocks_traversal_and_secret_files_fail_closed(tmp_path: Path) -> None:
    (tmp_path / "MyAPIKey.txt").write_text("sk-secret-1234567890", encoding="utf-8")
    (tmp_path / ".env.local").write_text("OPENROUTER_API_KEY=sk-1234567890", encoding="utf-8")

    traversal = read_repo_excerpt(tmp_path, "../secret.key")
    assert traversal["ok"] is False
    assert "blocked" in traversal["error"].lower()

    api_key_file = read_repo_excerpt(tmp_path, "MyAPIKey.txt")
    assert api_key_file["ok"] is False
    assert "sensitive" in api_key_file["error"].lower()

    env_file = read_repo_excerpt(tmp_path, ".env.local")
    assert env_file["ok"] is False
    assert "sensitive" in env_file["error"].lower()

    fake_dev_token = "sk-" + "abcd1234567890"
    fake_dev_path = "C:\\" + "Users\\" + "dev\\repo"
    scrubbed = scrub_egress_text(f"Token {fake_dev_token} at {fake_dev_path}")
    assert fake_dev_token not in scrubbed
    assert fake_dev_path not in scrubbed


def test_zero_antigravity_imports_in_investigative_engine() -> None:
    engine_path = (
        Path(__file__).resolve().parents[1]
        / "fractalpus"
        / "humanizer"
        / "investigative_engine.py"
    )
    tree = ast.parse(engine_path.read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    assert not any("antigravity" in mod.lower() for mod in imported)


def test_claim_anchoring_portal_pack_and_cli_investigate(tmp_path: Path, capsys: Any) -> None:
    anchors = anchor_factual_claims("PR #2670 is MERGED: 6/6 tests in 498.2ms for $0.02.")
    raws = {a.raw for a in anchors}
    assert {"#2670", "MERGED", "6/6", "498.2ms", "$0.02"}.issubset(raws)

    spec = get_investigative_humanizer_portal_spec()
    assert spec["schema"] == "smartscript.v2"
    assert spec["id"] == INVESTIGATIVE_HUMANIZER_PORTAL_ID
    assert [s["id"] for s in spec["stages"]] == [
        "s0_claim_anchor",
        "parallel_readonly_investigator",
        "s1_audience_triage",
        "storyteller_composer",
        "s0_fidelity_gate",
    ]

    portal_out = run_investigative_humanizer_portal(
        topic="Offline Portal Check",
        source_text="PR #2670 is MERGED with 6/6 green.",
        repo_root=tmp_path,
        metaphor="pit_crew",
        deterministic=True,
    )
    assert portal_out["portal_id"] == INVESTIGATIVE_HUMANIZER_PORTAL_ID
    assert portal_out["claims_preserved_ratio"] == 1.0

    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="cmd")
    HUMANIZER_SPEC.register_parser(sub)
    ns = parser.parse_args(
        [
            "humanizer",
            "investigate",
            "--topic",
            "CLI Smoke",
            "--text",
            "PR #2670 is LIVE_VERIFIED at $0.02.",
            "--repo-root",
            str(tmp_path),
            "--metaphor",
            "organism",
            "--audience",
            "executive",
            "--deterministic",
            "--json",
        ]
    )
    rc = HUMANIZER_SPEC.handler(ns)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["metaphor"] == "organism"
    assert payload["standalone_outside_harness"] is True
    assert payload["claims_preserved_ratio"] == 1.0
