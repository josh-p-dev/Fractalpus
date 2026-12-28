"""Behavioral tests for ``depot://org/board-batch`` (#3852)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import pack_loader
from fractalpus.smartscripts.constitution_kernel import _resolve_hmac_key, verify_receipt
from fractalpus.smartscripts.nozzles import board_batch


@pytest.fixture(autouse=True)
def _reset_metadata_cache() -> None:
    board_batch.clear_metadata_cache()
    yield
    board_batch.clear_metadata_cache()


def _fail_transport(query: str, variables: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    raise AssertionError(f"must not hit network (query={query[:60]!r}, headers={headers!r})")


def test_exports_contract() -> None:
    assert board_batch.NOZZLE_ID == "depot://org/board-batch"
    assert board_batch.NOZZLE_CLI_NAME == "board-batch"
    assert isinstance(board_batch.NOZZLE_SUMMARY, str) and board_batch.NOZZLE_SUMMARY.strip()
    assert callable(board_batch.run_board_batch)
    assert callable(board_batch.register_subparser)
    assert callable(board_batch.handle_cli)


@pytest.mark.parametrize(
    "field,value",
    [
        ("title", "token leak " + "ghp_" + "1234567890abcdef1234567890abcdef1234"),
        ("body", "fine-grained " + "github_" + "pat_" + "11ABCDEFG_0123456789abcdef"),
        ("body", "openai key " + "sk-" + "proj1234567890abcdef"),
        ("body", "google key " + "AIza" + "SyD_1234567890abcdef1234567890"),
        ("body", "aws key " + "AKIA" + "IOSFODNN7EXAMPLE"),
        ("body", "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIE..."),
        ("body", "file at " + "C:\\" + "Users\\" + "alice\\file.py"),
        ("body", "repo at " + "D:\\" + "secret\\repo"),
        ("title", "key in " + "/Users/" + "bob/key"),
        ("body", "dotenv at " + "/home/" + "dev/.env"),
        ("labels", "ghp_" + "secretlabel123"),
        ("labels", "C:\\" + "Users\\" + "alice\\label"),
    ],
)
def test_s0_airlock_blocks_secrets_and_local_paths_before_network(field: str, value: str) -> None:
    item: dict[str, Any] = {"title": "Safe title", "body": "Safe body", "labels": ["gen3"]}
    if field == "labels":
        item["labels"] = [value]
    else:
        item[field] = value

    receipt = board_batch.run_board_batch(
        [item],
        repo="josh-p-dev/Fractalpus",
        epic=3852,
        dry_run=False,
        transport=_fail_transport,
    )

    assert receipt["status"] == "airlock_blocked"
    assert receipt["airlock_passed"] is False
    assert receipt["graphql_roundtrips"] == 0
    assert receipt["created"] == []
    assert receipt["airlock_violations"]
    assert receipt["schema_version"] == "do.receipt.v1"
    assert receipt["nozzle_id"] == "depot://org/board-batch"
    assert isinstance(receipt["signature"], str) and len(receipt["signature"]) == 64


def test_aliased_graphql_builders_and_sub_issue_header() -> None:
    resolve_q, resolve_vars = board_batch.build_resolve_query(
        "josh-p-dev",
        "Fractalpus",
        labels=["nozzle", "gen3", "nozzle"],
        epic=3852,
    )
    assert "repository(owner: $owner, name: $name)" in resolve_q
    assert "label_0: label(name: $label_0)" in resolve_q
    assert "label_1: label(name: $label_1)" in resolve_q
    assert "label_2" not in resolve_q
    assert "epic: issue(number: $epic)" in resolve_q
    assert resolve_vars == {
        "owner": "josh-p-dev",
        "name": "Fractalpus",
        "label_0": "nozzle",
        "label_1": "gen3",
        "epic": 3852,
    }

    items = [
        {"title": "Item A", "body": "Body A", "labels": ["gen3", "nozzle"]},
        {"title": "Item B", "body": "Body B", "labels": ["gen3"]},
    ]
    label_map = {"gen3": "LA_gen3", "nozzle": "LA_nozzle"}
    create_q, create_vars = board_batch.build_create_issues_mutation("R_repo", items, label_map)
    assert "issue_0: createIssue(" in create_q
    assert "issue_1: createIssue(" in create_q
    assert create_vars["repoId"] == "R_repo"
    assert create_vars["labelIds_0"] == ["LA_gen3", "LA_nozzle"]
    assert create_vars["labelIds_1"] == ["LA_gen3"]

    link_q, link_vars = board_batch.build_link_sub_issues_mutation("I_epic", ["I_10", "I_11"])
    assert "link_0: addSubIssue(" in link_q
    assert "link_1: addSubIssue(" in link_q
    assert link_vars == {"epicId": "I_epic", "sub_0": "I_10", "sub_1": "I_11"}

    calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []
    next_num = 100

    def fake_transport(query: str, variables: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        nonlocal next_num
        calls.append((query, variables, headers))
        if query.startswith("query ResolveBoardBatch"):
            return {
                "data": {
                    "repository": {
                        "id": "R_repo",
                        "label_0": {"id": "LA_gen3", "name": "gen3"},
                        "label_1": {"id": "LA_nozzle", "name": "nozzle"},
                        "epic": {"id": "I_epic", "number": 3852, "url": "https://github.com/josh-p-dev/Fractalpus/issues/3852"},
                    }
                }
            }
        if query.startswith("mutation BatchCreateIssues"):
            data: dict[str, Any] = {}
            idx = 0
            while f"title_{idx}" in variables:
                next_num += 1
                data[f"issue_{idx}"] = {
                    "issue": {
                        "id": f"I_{next_num}",
                        "number": next_num,
                        "url": f"https://github.com/josh-p-dev/Fractalpus/issues/{next_num}",
                        "title": variables[f"title_{idx}"],
                    }
                }
                idx += 1
            return {"data": data}
        if query.startswith("mutation BatchLinkSubIssues"):
            assert headers.get("GraphQL-Features") == "sub_issues"
            return {"data": {"link_0": {"issue": {"number": 3852}, "subIssue": {"number": 101}}}}
        raise AssertionError(f"Unexpected query: {query}")

    receipt1 = board_batch.run_board_batch(items, repo="josh-p-dev/Fractalpus", epic=3852, transport=fake_transport)
    assert receipt1["status"] == "ok"
    assert receipt1["graphql_roundtrips"] == 3
    assert receipt1["airlock_passed"] is True
    assert len(receipt1["created"]) == 2
    assert receipt1["created"][0]["epic"] == 3852
    assert receipt1["created"][0]["title"] == "Item A"
    assert calls[2][2].get("GraphQL-Features") == "sub_issues"

    # Second run reuses in-process metadata cache (0 resolve roundtrips).
    receipt2 = board_batch.run_board_batch(items, repo="josh-p-dev/Fractalpus", epic=3852, transport=fake_transport)
    assert receipt2["status"] == "ok"
    assert receipt2["graphql_roundtrips"] == 2
    assert len(receipt2["created"]) == 2


def test_secondary_rate_limit_backoff_and_adaptive_chunking(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded_sleeps: list[float] = []
    monkeypatch.setattr(board_batch.time, "sleep", lambda s: recorded_sleeps.append(s))

    items = [{"title": f"Task {i}", "body": f"Details {i}", "labels": ["gen3"]} for i in range(4)]
    create_batch_sizes: list[int] = []
    link_batch_sizes: list[int] = []
    issued = 0

    def rate_limiting_transport(query: str, variables: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        nonlocal issued
        if query.startswith("query ResolveBoardBatch"):
            return {
                "data": {
                    "repository": {
                        "id": "R_repo",
                        "label_0": {"id": "LA_gen3", "name": "gen3"},
                        "epic": {"id": "I_epic", "number": 3852, "url": "https://github.com/josh-p-dev/Fractalpus/issues/3852"},
                    }
                }
            }
        if query.startswith("mutation BatchCreateIssues"):
            titles = [v for k, v in variables.items() if k.startswith("title_")]
            create_batch_sizes.append(len(titles))
            if len(titles) == 4:
                return {
                    "http_status": 403,
                    "retry_after": 2.5,
                    "errors": [{"message": "You have exceeded a secondary rate limit: content was submitted too quickly."}],
                }
            if len(titles) == 2 and titles[0] == "Task 2":
                raise board_batch.GraphQLRequestError(
                    "HTTP 429 too many requests",
                    http_status=429,
                )
            data: dict[str, Any] = {}
            for idx, title in enumerate(titles):
                issued += 1
                data[f"issue_{idx}"] = {
                    "issue": {
                        "id": f"I_{200 + issued}",
                        "number": 200 + issued,
                        "url": f"https://github.com/josh-p-dev/Fractalpus/issues/{200 + issued}",
                        "title": title,
                    }
                }
            return {"data": data}
        if query.startswith("mutation BatchLinkSubIssues"):
            assert headers.get("GraphQL-Features") == "sub_issues"
            subs = [v for k, v in variables.items() if k.startswith("sub_")]
            link_batch_sizes.append(len(subs))
            if len(subs) == 4:
                return {
                    "errors": [{"message": "was submitted too quickly"}],
                }
            return {"data": {}}
        raise AssertionError(f"Unexpected query: {query}")

    receipt = board_batch.run_board_batch(
        items,
        repo="josh-p-dev/Fractalpus",
        epic=3852,
        transport=rate_limiting_transport,
    )

    assert receipt["status"] == "ok"
    assert len(receipt["created"]) == 4
    assert [c["title"] for c in receipt["created"]] == [f"Task {i}" for i in range(4)]
    # Proves adaptive splitting occurred on both create (4 -> 2, 2 -> 1, 1) and link (4 -> 2, 2).
    assert create_batch_sizes == [4, 2, 2, 1, 1]
    assert link_batch_sizes == [4, 2, 2]
    assert 2.5 in recorded_sleeps
    assert len(recorded_sleeps) == 3
    assert all(delay > 0 for delay in recorded_sleeps)
    assert receipt["graphql_roundtrips"] == 1 + len(create_batch_sizes) + len(link_batch_sizes)


def test_dry_run_emits_verifiable_hmac_receipt() -> None:
    secret_key = "test-board-batch-hmac-key"
    receipt = board_batch.run_board_batch(
        [{"title": "Dry run item", "body": "Safe body", "labels": ["gen3"]}],
        repo="josh-p-dev/Fractalpus",
        epic=3852,
        dry_run=True,
        secret_key=secret_key,
        transport=_fail_transport,
    )

    assert receipt["schema_version"] == "do.receipt.v1"
    assert receipt["nozzle_id"] == "depot://org/board-batch"
    assert receipt["status"] == "dry_run"
    assert receipt["dry_run"] is True
    assert receipt["graphql_roundtrips"] == 0
    assert receipt["elapsed_ms"] >= 0
    assert receipt["airlock_passed"] is True
    assert receipt["planned_count"] == 1
    assert isinstance(receipt["signature"], str) and receipt["signature"]

    assert verify_receipt(receipt, secret_key) is True
    tampered = dict(receipt)
    tampered["planned_count"] = 999
    assert verify_receipt(tampered, secret_key) is False


def test_declarative_pack_loads_via_pack_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    repo_packs_dir = Path(__file__).resolve().parents[1] / "smartscripts" / "packs"
    monkeypatch.setattr(pack_loader, "get_packs_dir", lambda: repo_packs_dir)
    pack_loader.clear_pack_cache()
    pack = pack_loader.load_declarative_pack("board-batch")
    assert pack["id"] == "board-batch"
    assert pack["uri"] == "depot://org/board-batch"
    assert pack["schema_version"] == "smartscript.v2.1"
    assert pack["nozzle_module"] == "fractalpus.smartscripts.nozzles.board_batch"
    assert pack["default_dry_run"] is True
    assert pack["mutates_when_apply"] is True
    assert pack["uses_jev"] is False
    assert pack["maturity"] == {"stage": 1, "provenance": "s0_deterministic"}


def test_cli_register_subparser_and_handle_cli_end_to_end(capsys: pytest.CaptureFixture[str]) -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    sub = board_batch.register_subparser(subparsers)
    assert sub is not None

    items_payload = json.dumps([{"title": "CLI issue", "body": "Safe CLI body", "labels": ["gen3"]}])
    args = parser.parse_args(
        ["board-batch", "--epic", "3852", "--dry-run", "--json", "--items-json", items_payload]
    )
    rc = board_batch.handle_cli(args)
    assert rc == 0

    out = capsys.readouterr().out.strip()
    receipt = json.loads(out)
    assert receipt["schema_version"] == "do.receipt.v1"
    assert receipt["nozzle_id"] == "depot://org/board-batch"
    assert receipt["status"] == "dry_run"
    assert receipt["epic"] == 3852
    assert receipt["graphql_roundtrips"] == 0
    assert receipt["airlock_passed"] is True
    assert verify_receipt(receipt, _resolve_hmac_key()) is True

    # Airlock violation via CLI returns exit code 2 and never hits network.
    bad_payload = json.dumps([{"title": "Leak ghp_abc1234567890", "body": "bad"}])
    bad_args = parser.parse_args(["board-batch", "--json", "--items-json", bad_payload])
    bad_rc = board_batch.handle_cli(bad_args)
    assert bad_rc == 2
    bad_receipt = json.loads(capsys.readouterr().out.strip())
    assert bad_receipt["status"] == "airlock_blocked"
    assert bad_receipt["airlock_passed"] is False
    assert bad_receipt["graphql_roundtrips"] == 0
