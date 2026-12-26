#!/usr/bin/env python3
"""Default-ON workspace-local Living MCP mount and verifier (stdlib-only).

Discovers Fractalpus MCP tools dynamically at runtime, writes or merges an
isolated stdio MCP server descriptor (never shell-wrapped, strictly pinned to
``PYTHONPATH=""`` and ``--repo-root <workspace>``), optionally verifies the
live JSON-RPC 2.0 stdio contract, and records capability-ledger events.
"""

from __future__ import annotations

import argparse
import copy
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

DEFAULT_DESCRIPTOR_REL_PATH = ".ops/mcp_server_descriptor.json"
DEFAULT_LEDGER_REL_PATH = ".ops/capability_ledger.jsonl"
SERVER_NAME = "fractalpus"
SCHEMA_VERSION = "1.0"
ISOLATION_MODE = "workspace_local"
CAPABILITY_ID = "living_mcp_mount"
CAPABILITY_KIND = "mcp_server"
PROTOCOL_VERSION = "2024-11-05"

VALID_COMMAND_MODES = ("auto", "cli", "python_module")
CORE_TOOL_CATEGORIES = (
    "status",
    "doctor",
    "memory_query",
    "smartscript",
    "architect",
)
FORBIDDEN_SHELL_WRAPPERS = frozenset(
    {"powershell", "pwsh", "cmd", "bash", "sh", "zsh", "fish", "ksh", "csh"}
)
SHELL_META_TOKENS = ("&&", "||", ";", "|", "`", "$(")


def _discover_tools() -> list[dict[str, Any]]:
    from fractalpus.mcp_server.tools import list_tools

    tools = list_tools()
    if not isinstance(tools, list):
        raise RuntimeError("fractalpus.mcp_server.tools.list_tools() did not return a list")
    return tools


def _extract_tool_names(tools: list[dict[str, Any]]) -> list[str]:
    names: list[str] = []
    for item in tools:
        if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"].strip():
            names.append(item["name"].strip())
    return sorted(set(names))


def _missing_core_categories(tool_names: list[str]) -> list[str]:
    lowered = [name.lower() for name in tool_names]
    missing: list[str] = []
    for category in CORE_TOOL_CATEGORIES:
        if not any(category in name for name in lowered):
            missing.append(category)
    return missing


def _normalize_command_stem(command: str) -> str:
    base = Path(command.replace("\\", "/")).name.lower().strip()
    for suffix in (".exe", ".cmd", ".bat"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    return base


def _validate_command_string(command: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(command, str) or not command.strip():
        return ["server command must be a non-empty string"]
    stem = _normalize_command_stem(command)
    if stem in FORBIDDEN_SHELL_WRAPPERS:
        errors.append(f"server command must not use shell wrapper: {command!r}")
    for token in SHELL_META_TOKENS:
        if token in command:
            errors.append(f"server command contains forbidden shell metacharacter {token!r}")
            break
    return errors


def _extract_repo_root_arg(args: Any) -> str | None:
    if not isinstance(args, list):
        return None
    for idx, item in enumerate(args):
        if item == "--repo-root" and idx + 1 < len(args) and isinstance(args[idx + 1], str):
            return args[idx + 1]
        if isinstance(item, str) and item.startswith("--repo-root="):
            return item.split("=", 1)[1]
    return None


def _paths_equal(candidate: Any, expected: Path) -> bool:
    if not isinstance(candidate, str) or not candidate.strip():
        return False
    try:
        return Path(candidate).resolve() == expected.resolve()
    except OSError:
        return False


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(target.parent),
            delete=False,
            prefix=".tmp_mcp_",
            suffix=".json",
        ) as handle:
            tmp_path = handle.name
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, str(target))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _load_existing_json(target: Path) -> dict[str, Any] | None:
    if not target.exists():
        return None
    raw = target.read_text(encoding="utf-8")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError(f"existing config at {target} must be a JSON object")
    return parsed


def _emit_ledger(
    ledger_path: Path,
    *,
    state: str,
    detail: dict[str, Any],
    parent_event_id: str | None = None,
    execution_id: str | None = None,
) -> dict[str, Any]:
    from fractalpus.smartscripts.recorder import emit_capability_ledger_event

    return emit_capability_ledger_event(
        ledger_path,
        capability_id=CAPABILITY_ID,
        state=state,
        kind=CAPABILITY_KIND,
        detail=detail,
        parent_event_id=parent_event_id,
        execution_id=execution_id,
    )


def _encode_jsonrpc_requests(requests: list[dict[str, Any]]) -> bytes:
    return "".join(json.dumps(req) + "\n" for req in requests).encode("utf-8")


def _parse_jsonrpc_responses(raw: bytes) -> dict[Any, dict[str, Any]]:
    responses: dict[Any, dict[str, Any]] = {}
    text = raw.decode("utf-8", errors="replace")
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        msg = json.loads(stripped)
        if isinstance(msg, dict) and "id" in msg:
            responses[msg["id"]] = msg
    return responses


def build_mcp_server_descriptor(
    repo_root: str | Path,
    *,
    server_name: str = SERVER_NAME,
    command_mode: str = "auto",
    python_executable: str | None = None,
) -> dict[str, Any]:
    """Build a workspace-local Living MCP server descriptor."""
    if command_mode not in VALID_COMMAND_MODES:
        raise ValueError(
            f"invalid command_mode {command_mode!r}; expected one of {VALID_COMMAND_MODES}"
        )
    resolved_root = Path(repo_root).resolve()
    tool_names = _extract_tool_names(_discover_tools())
    missing = _missing_core_categories(tool_names)
    if missing:
        raise RuntimeError(
            f"missing required core living MCP tool categories: {', '.join(missing)}"
        )

    use_cli = command_mode == "cli" or (
        command_mode == "auto" and bool(shutil.which("fractalpus"))
    )
    if use_cli:
        command = "fractalpus"
        args = ["mcp", "serve", "--repo-root", str(resolved_root)]
    else:
        command = python_executable or sys.executable
        args = ["-m", "fractalpus", "mcp", "serve", "--repo-root", str(resolved_root)]

    cmd_errors = _validate_command_string(command)
    if cmd_errors:
        raise ValueError("; ".join(cmd_errors))

    return {
        "schema_version": SCHEMA_VERSION,
        "server_name": server_name,
        "isolation": ISOLATION_MODE,
        "cross_project_leakage_blocked": True,
        "workspace_root": str(resolved_root),
        "tools": tool_names,
        "mcpServers": {
            server_name: {
                "command": command,
                "args": args,
                "cwd": str(resolved_root),
                "env": {"PYTHONPATH": ""},
                "transport": "stdio",
                "workspace_root": str(resolved_root),
            }
        },
    }


def _merge_descriptor(
    existing: dict[str, Any] | None,
    descriptor: dict[str, Any],
    *,
    server_name: str,
    target_is_explicit: bool,
) -> dict[str, Any]:
    if existing is None:
        return copy.deepcopy(descriptor)

    existing_servers = existing.get("mcpServers")
    if existing_servers is not None and not isinstance(existing_servers, dict):
        raise ValueError("existing mcpServers field must be a JSON object")

    is_external = target_is_explicit and existing.get("isolation") != ISOLATION_MODE
    if is_external:
        merged = copy.deepcopy(existing)
        servers = copy.deepcopy(existing_servers) if isinstance(existing_servers, dict) else {}
        servers[server_name] = copy.deepcopy(descriptor["mcpServers"][server_name])
        merged["mcpServers"] = servers
        return merged

    merged = copy.deepcopy(existing)
    for key, value in descriptor.items():
        if key == "mcpServers":
            servers = (
                copy.deepcopy(existing_servers) if isinstance(existing_servers, dict) else {}
            )
            servers[server_name] = copy.deepcopy(value[server_name])
            merged["mcpServers"] = servers
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def verify_living_mcp_mount(
    repo_root: str | Path,
    *,
    descriptor_path: str | Path | None = None,
    server_name: str = SERVER_NAME,
    probe_stdio: bool = True,
    probe_subprocess: bool = False,
) -> dict[str, Any]:
    """Fail-closed verification of a workspace-local Living MCP mount."""
    resolved_root = Path(repo_root).resolve()
    target = (
        Path(descriptor_path).resolve()
        if descriptor_path is not None
        else (resolved_root / DEFAULT_DESCRIPTOR_REL_PATH).resolve()
    )
    errors: list[str] = []
    checks: dict[str, Any] = {
        "descriptor_valid": False,
        "server_entry_valid": False,
        "stdio_probe": None,
        "subprocess_probe": None,
    }

    if not target.exists():
        errors.append(f"descriptor does not exist: {target}")
        return {
            "ok": False,
            "errors": errors,
            "checks": checks,
            "workspace_root": str(resolved_root),
            "descriptor_path": str(target),
            "server_name": server_name,
        }

    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"failed to parse descriptor JSON: {exc}")
        return {
            "ok": False,
            "errors": errors,
            "checks": checks,
            "workspace_root": str(resolved_root),
            "descriptor_path": str(target),
            "server_name": server_name,
        }

    if not isinstance(data, dict):
        errors.append("descriptor root must be a JSON object")
        return {
            "ok": False,
            "errors": errors,
            "checks": checks,
            "workspace_root": str(resolved_root),
            "descriptor_path": str(target),
            "server_name": server_name,
        }
    checks["descriptor_valid"] = True

    servers = data.get("mcpServers")
    entry = servers.get(server_name) if isinstance(servers, dict) else None
    entry_errors: list[str] = []
    if not isinstance(entry, dict):
        entry_errors.append(f"mcpServers[{server_name!r}] missing or not an object")
    else:
        env = entry.get("env")
        if not isinstance(env, dict) or env.get("PYTHONPATH") != "":
            entry_errors.append('server env.PYTHONPATH must be strictly ""')

        if not _paths_equal(entry.get("cwd"), resolved_root):
            entry_errors.append(
                f"server cwd {entry.get('cwd')!r} does not resolve to {resolved_root}"
            )

        args = entry.get("args")
        if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
            entry_errors.append("server args must be a list of strings")
        else:
            repo_arg = _extract_repo_root_arg(args)
            if repo_arg is None or not _paths_equal(repo_arg, resolved_root):
                entry_errors.append(
                    f"server --repo-root arg {repo_arg!r} does not resolve to {resolved_root}"
                )

        if "workspace_root" in entry and not _paths_equal(
            entry.get("workspace_root"), resolved_root
        ):
            entry_errors.append(
                f"server workspace_root {entry.get('workspace_root')!r} does not resolve to {resolved_root}"
            )
        if "workspace_root" in data and not _paths_equal(
            data.get("workspace_root"), resolved_root
        ):
            entry_errors.append(
                f"descriptor workspace_root {data.get('workspace_root')!r} does not resolve to {resolved_root}"
            )

        entry_errors.extend(_validate_command_string(entry.get("command")))

    if entry_errors:
        errors.extend(entry_errors)
    else:
        checks["server_entry_valid"] = True

    if probe_stdio:
        stdio_detail: dict[str, Any] = {"ok": False}
        try:
            from fractalpus.mcp_server.server import MCPServer

            requests = [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "mount_living_mcp_verifier", "version": SCHEMA_VERSION},
                    },
                },
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "fractalpus_status", "arguments": {}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "fractalpus_exorcise", "arguments": {"subpath": "../"}},
                },
            ]
            in_stream = io.BytesIO(_encode_jsonrpc_requests(requests))
            out_stream = io.BytesIO()
            server = MCPServer(repo_root=resolved_root)
            server.serve_stdio(in_stream=in_stream, out_stream=out_stream)
            responses = _parse_jsonrpc_responses(out_stream.getvalue())

            stdio_errors: list[str] = []
            init_res = (responses.get(1) or {}).get("result")
            if not isinstance(init_res, dict) or not all(
                k in init_res for k in ("protocolVersion", "capabilities", "serverInfo")
            ):
                stdio_errors.append("stdio initialize response missing required fields")

            list_res = (responses.get(2) or {}).get("result")
            tools = list_res.get("tools") if isinstance(list_res, dict) else None
            tool_names = _extract_tool_names(tools) if isinstance(tools, list) else []
            missing_cats = _missing_core_categories(tool_names)
            if not isinstance(tools, list) or missing_cats:
                stdio_errors.append(
                    f"stdio tools/list missing core categories: {', '.join(missing_cats) or 'invalid tools list'}"
                )

            status_res = (responses.get(3) or {}).get("result")
            if not isinstance(status_res, dict) or status_res.get("isError") is not False:
                stdio_errors.append("stdio fractalpus_status call did not return isError=False")

            exorcise_res = (responses.get(4) or {}).get("result")
            if not isinstance(exorcise_res, dict) or exorcise_res.get("isError") is not True:
                stdio_errors.append(
                    "stdio fractalpus_exorcise('../') traversal guard did not return isError=True"
                )

            stdio_detail = {
                "ok": len(stdio_errors) == 0,
                "tool_count": len(tool_names),
                "missing_categories": missing_cats,
                "errors": stdio_errors,
            }
            errors.extend(stdio_errors)
        except Exception as exc:
            msg = f"stdio probe failed: {exc}"
            stdio_detail = {"ok": False, "errors": [msg]}
            errors.append(msg)
        checks["stdio_probe"] = stdio_detail

    if probe_subprocess:
        sub_detail: dict[str, Any] = {"ok": False}
        if not checks["server_entry_valid"] or not isinstance(entry, dict):
            msg = "subprocess probe skipped because server entry is invalid"
            sub_detail = {"ok": False, "errors": [msg]}
            errors.append(msg)
        else:
            try:
                cmd = [entry["command"], *entry["args"]]
                requests = [
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": PROTOCOL_VERSION,
                            "capabilities": {},
                            "clientInfo": {
                                "name": "mount_living_mcp_subprocess",
                                "version": SCHEMA_VERSION,
                            },
                        },
                    },
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                ]
                proc = subprocess.run(
                    cmd,
                    input=_encode_jsonrpc_requests(requests),
                    capture_output=True,
                    env={**os.environ, "PYTHONPATH": ""},
                    cwd=str(resolved_root),
                    timeout=30,
                    check=False,
                )
                sub_errors: list[str] = []
                if proc.returncode != 0:
                    stderr_text = proc.stderr.decode("utf-8", errors="replace").strip()
                    sub_errors.append(
                        f"subprocess exited with code {proc.returncode}: {stderr_text[:200]}"
                    )
                responses = _parse_jsonrpc_responses(proc.stdout)
                init_res = (responses.get(1) or {}).get("result")
                if not isinstance(init_res, dict) or not all(
                    k in init_res for k in ("protocolVersion", "serverInfo")
                ):
                    sub_errors.append("subprocess initialize response missing required fields")

                list_res = (responses.get(2) or {}).get("result")
                tools = list_res.get("tools") if isinstance(list_res, dict) else None
                tool_names = _extract_tool_names(tools) if isinstance(tools, list) else []
                missing_cats = _missing_core_categories(tool_names)
                if not isinstance(tools, list) or missing_cats:
                    sub_errors.append(
                        f"subprocess tools/list missing core categories: {', '.join(missing_cats) or 'invalid tools list'}"
                    )

                sub_detail = {
                    "ok": len(sub_errors) == 0,
                    "returncode": proc.returncode,
                    "tool_count": len(tool_names),
                    "missing_categories": missing_cats,
                    "errors": sub_errors,
                }
                errors.extend(sub_errors)
            except Exception as exc:
                msg = f"subprocess probe failed: {exc}"
                sub_detail = {"ok": False, "errors": [msg]}
                errors.append(msg)
        checks["subprocess_probe"] = sub_detail

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "checks": checks,
        "workspace_root": str(resolved_root),
        "descriptor_path": str(target),
        "server_name": server_name,
    }


def mount_living_mcp(
    repo_root: str | Path,
    *,
    target_config_path: str | Path | None = None,
    server_name: str = SERVER_NAME,
    command_mode: str = "auto",
    dry_run: bool = False,
    verify_live: bool = False,
    record_ledger: bool = True,
    ledger_path: str | Path | None = None,
) -> dict[str, Any]:
    """Mount (or merge) the workspace-local Living MCP descriptor idempotently."""
    resolved_root = Path(repo_root).resolve()
    target_is_explicit = target_config_path is not None
    target = (
        Path(target_config_path).resolve()
        if target_is_explicit
        else (resolved_root / DEFAULT_DESCRIPTOR_REL_PATH).resolve()
    )

    descriptor = build_mcp_server_descriptor(
        resolved_root,
        server_name=server_name,
        command_mode=command_mode,
    )
    existing = _load_existing_json(target)
    payload = _merge_descriptor(
        existing,
        descriptor,
        server_name=server_name,
        target_is_explicit=target_is_explicit,
    )
    changed = existing is None or existing != payload

    if changed and not dry_run:
        _atomic_write_json(target, payload)

    result: dict[str, Any] = {
        "ok": True,
        "changed": changed,
        "dry_run": dry_run,
        "target_path": str(target),
        "server_name": server_name,
        "workspace_root": str(resolved_root),
        "descriptor": payload,
    }

    verification: dict[str, Any] | None = None
    if verify_live and not dry_run:
        verification = verify_living_mcp_mount(
            resolved_root,
            descriptor_path=target,
            server_name=server_name,
            probe_stdio=True,
            probe_subprocess=False,
        )
        result["verification"] = verification
        result["ok"] = bool(verification.get("ok"))

    if record_ledger and not dry_run:
        resolved_ledger = (
            Path(ledger_path).resolve()
            if ledger_path is not None
            else (resolved_root / DEFAULT_LEDGER_REL_PATH).resolve()
        )
        invoked_detail = {
            "target_path": str(target),
            "server_name": server_name,
            "changed": changed,
            "verify_live": verify_live,
            "tool_count": len(descriptor["tools"]),
        }
        invoked_event = _emit_ledger(
            resolved_ledger,
            state="invoked",
            detail=invoked_detail,
        )
        if result["ok"] and (verification is None or bool(verification.get("ok"))):
            _emit_ledger(
                resolved_ledger,
                state="effective",
                detail={
                    "target_path": str(target),
                    "server_name": server_name,
                    "changed": changed,
                    "verified": verification is not None,
                },
                parent_event_id=invoked_event.get("event_id"),
                execution_id=invoked_event.get("execution_id"),
            )
        result["ledger_path"] = str(resolved_ledger)

    return result


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Mount and verify the workspace-local Fractalpus Living MCP server."
    )
    parser.add_argument(
        "--repo",
        default=".",
        help="Path to the workspace repository root (default: current directory).",
    )
    parser.add_argument(
        "--target",
        default=None,
        help=f"Optional target MCP config path (default: <repo>/{DEFAULT_DESCRIPTOR_REL_PATH}).",
    )
    parser.add_argument(
        "--server-name",
        default=SERVER_NAME,
        help=f"MCP server entry name (default: {SERVER_NAME}).",
    )
    parser.add_argument(
        "--command-mode",
        choices=list(VALID_COMMAND_MODES),
        default="auto",
        help="Command resolution mode: auto, cli, or python_module.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute the descriptor/merge without writing files or emitting ledger events.",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Run fail-closed verification after mounting.",
    )
    parser.add_argument(
        "--probe-subprocess",
        action="store_true",
        help="When --verify is set, also probe the real command subprocess over stdio.",
    )
    parser.add_argument(
        "--no-ledger",
        action="store_true",
        help="Skip emitting capability-ledger events.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    try:
        defer_verify = bool(args.verify and args.probe_subprocess and not args.dry_run)
        result = mount_living_mcp(
            args.repo,
            target_config_path=args.target,
            server_name=args.server_name,
            command_mode=args.command_mode,
            dry_run=args.dry_run,
            verify_live=(args.verify and not defer_verify),
            record_ledger=(not args.no_ledger and not defer_verify),
        )
        if defer_verify:
            verification = verify_living_mcp_mount(
                args.repo,
                descriptor_path=result["target_path"],
                server_name=args.server_name,
                probe_stdio=True,
                probe_subprocess=True,
            )
            result["verification"] = verification
            result["ok"] = bool(verification.get("ok"))
            if not args.no_ledger:
                resolved_ledger = (
                    Path(args.repo).resolve() / DEFAULT_LEDGER_REL_PATH
                ).resolve()
                invoked_event = _emit_ledger(
                    resolved_ledger,
                    state="invoked",
                    detail={
                        "target_path": result["target_path"],
                        "server_name": args.server_name,
                        "changed": result["changed"],
                        "verify_live": True,
                        "probe_subprocess": True,
                    },
                )
                if result["ok"]:
                    _emit_ledger(
                        resolved_ledger,
                        state="effective",
                        detail={
                            "target_path": result["target_path"],
                            "server_name": args.server_name,
                            "changed": result["changed"],
                            "verified": True,
                            "probe_subprocess": True,
                        },
                        parent_event_id=invoked_event.get("event_id"),
                        execution_id=invoked_event.get("execution_id"),
                    )
                result["ledger_path"] = str(resolved_ledger)
    except (ValueError, RuntimeError, OSError, json.JSONDecodeError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        status = "ok" if result["ok"] else "failed"
        print(
            f"[{status}] target={result['target_path']} changed={result['changed']} dry_run={result['dry_run']}"
        )
        verification = result.get("verification")
        if isinstance(verification, dict) and verification.get("errors"):
            for err in verification["errors"]:
                print(f"  - {err}", file=sys.stderr)

    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
