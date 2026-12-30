"""Cellular CLI command: ``fractalpus new``.

Scaffolds runnable ``smartscript.v2`` playbooks, workflows, and reusable depot
pack templates with pure-stdlib DAG/port validation, optional
``fractalpus.depot.pipeline_uses`` integration, and overwrite protection.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_VAR_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_INPUT_REF_RE = re.compile(r"\$\{\{\s*inputs\.([A-Za-z_][A-Za-z0-9_-]*)\s*\}\}")
_STEP_OUT_REF_RE = re.compile(
    r"\$\{\{\s*steps\.([A-Za-z0-9_-]+)\.outputs\.([A-Za-z0-9_-]+)\s*\}\}"
)
_SUPPORTED_KINDS = ("playbook", "smartscript", "template")

_BUILTIN_STARTERS: dict[str, dict[str, Any]] = {
    "ship-feature": {
        "filename": "ship-feature.smartscript.json",
        "description": "Branch, implement, run targeted tests/lint, open PR, and prepare ship receipt.",
        "tags": ["git", "pr", "ci", "shipping"],
        "inputs": {
            "branch": {"type": "string", "description": "Feature branch name."},
            "summary": {"type": "string", "description": "Concise change summary for PR."},
        },
        "steps": [
            {
                "id": "plan",
                "name": "Prepare Change Plan",
                "kind": "command",
                "description": "Capture current git status and branch diff summary.",
                "depends_on": [],
                "command": "git status --short",
                "outputs": ["status:string"],
            },
            {
                "id": "verify",
                "name": "Run Targeted Verification",
                "kind": "command",
                "description": "Run fast lint and targeted test checks before PR.",
                "depends_on": ["plan"],
                "command": "ruff check .",
                "outputs": ["report:string"],
            },
            {
                "id": "receipt",
                "name": "Emit Ship Receipt",
                "kind": "command",
                "description": "Format concise ship-readiness summary with verification output.",
                "depends_on": ["verify"],
                "command": "python -c \"print('ready')\"",
                "outputs": ["summary:string"],
            },
        ],
        "outputs": {
            "status": "${{ steps.plan.outputs.status }}",
            "report": "${{ steps.verify.outputs.report }}",
            "summary": "${{ steps.receipt.outputs.summary }}",
        },
    },
    "morning-briefing": {
        "filename": "morning-briefing.smartscript.json",
        "description": "Collect repo status, open items, and overnight health into a morning digest.",
        "tags": ["briefing", "status", "ops"],
        "inputs": {
            "repo_root": {"type": "string", "description": "Target repository path."},
        },
        "steps": [
            {
                "id": "git_state",
                "name": "Check Git State",
                "kind": "command",
                "description": "Read recent commits and working tree state.",
                "depends_on": [],
                "command": "git log -n 5 --oneline",
                "outputs": ["commits:string"],
            },
            {
                "id": "digest",
                "name": "Compile Briefing Digest",
                "kind": "command",
                "description": "Synthesize status digest from collected signals.",
                "depends_on": ["git_state"],
                "command": "python -c \"print('briefing ready')\"",
                "outputs": ["digest:string"],
            },
        ],
        "outputs": {
            "commits": "${{ steps.git_state.outputs.commits }}",
            "digest": "${{ steps.digest.outputs.digest }}",
        },
    },
    "visual-qa-sweep": {
        "filename": "visual-qa-sweep.smartscript.json",
        "description": "Sweep target pages or views and record visual QA findings and regressions.",
        "tags": ["qa", "visual", "ui"],
        "inputs": {
            "target_url": {"type": "string", "description": "URL or local route to inspect."},
        },
        "steps": [
            {
                "id": "capture",
                "name": "Capture Views",
                "kind": "command",
                "description": "Capture screenshots/DOM state for visual inspection.",
                "depends_on": [],
                "command": "python -c \"print('captured')\"",
                "outputs": ["artifacts:string"],
            },
            {
                "id": "audit",
                "name": "Evaluate Visual Checks",
                "kind": "command",
                "description": "Check layout, contrast, overflow, and interactive affordances.",
                "depends_on": ["capture"],
                "command": "python -c \"print('audit complete')\"",
                "outputs": ["findings:string"],
            },
        ],
        "outputs": {
            "artifacts": "${{ steps.capture.outputs.artifacts }}",
            "findings": "${{ steps.audit.outputs.findings }}",
        },
    },
    "security-hygiene-audit": {
        "filename": "security-hygiene-audit.smartscript.json",
        "description": "Audit staged diffs and workspace files for secrets, unsafe paths, and hygiene issues.",
        "tags": ["security", "hygiene", "audit"],
        "inputs": {
            "scope": {"type": "string", "description": "Directory or ref scope to audit."},
        },
        "steps": [
            {
                "id": "scan_files",
                "name": "Scan Workspace Hygiene",
                "kind": "command",
                "description": "Check tracked files for secret patterns or forbidden paths.",
                "depends_on": [],
                "command": "git status --short",
                "outputs": ["matches:string"],
            },
            {
                "id": "report",
                "name": "Emit Hygiene Report",
                "kind": "command",
                "description": "Summarize audit status and recommended remediations.",
                "depends_on": ["scan_files"],
                "command": "python -c \"print('hygiene clean')\"",
                "outputs": ["report:string"],
            },
        ],
        "outputs": {
            "matches": "${{ steps.scan_files.outputs.matches }}",
            "report": "${{ steps.report.outputs.report }}",
        },
    },
}

_DEFAULT_SAFETY_RAILS: dict[str, Any] = {
    "no_secrets": True,
    "allow_destructive": False,
    "require_clean_worktree": False,
}


def _repo_playbooks_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "playbooks"


def _starter_search_paths(starter_name: str) -> list[Path]:
    filename = _BUILTIN_STARTERS[starter_name]["filename"]
    candidates = [
        _repo_playbooks_dir() / filename,
        Path.cwd() / "playbooks" / filename,
    ]
    seen: set[Path] = set()
    unique: list[Path] = []
    for path in candidates:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            unique.append(resolved)
    return unique


def _resolve_starter_file(starter_name: str) -> Path | None:
    for candidate in _starter_search_paths(starter_name):
        if candidate.is_file():
            return candidate
    return None


def _build_embedded_starter(starter_name: str) -> dict[str, Any]:
    meta = _BUILTIN_STARTERS[starter_name]
    return {
        "schema_version": "smartscript.v2",
        "id": starter_name,
        "name": starter_name,
        "description": meta["description"],
        "version": "1.0.0",
        "tags": list(meta["tags"]),
        "inputs": json.loads(json.dumps(meta["inputs"])),
        "outputs": json.loads(json.dumps(meta["outputs"])),
        "steps": json.loads(json.dumps(meta["steps"])),
        "safety_rails": dict(_DEFAULT_SAFETY_RAILS),
    }


def _build_generic_workflow(name: str, kind: str) -> dict[str, Any]:
    description = (
        f"Runnable SmartScript v2 {kind} '{name}' with typed steps and safety rails."
    )
    return {
        "schema_version": "smartscript.v2",
        "id": name,
        "name": name,
        "description": description,
        "version": "1.0.0",
        "tags": [kind, "scaffold"],
        "inputs": {
            "target": {
                "type": "string",
                "description": "Primary target path or identifier for this workflow.",
            }
        },
        "outputs": {
            "result": "${{ steps.summarize.outputs.summary }}",
        },
        "steps": [
            {
                "id": "inspect",
                "name": "Inspect Inputs",
                "kind": "command",
                "description": "Collect baseline context before running workflow actions.",
                "depends_on": [],
                "command": "python -c \"print('inspect ok')\"",
                "outputs": ["context:string"],
            },
            {
                "id": "summarize",
                "name": "Summarize Result",
                "kind": "command",
                "description": "Produce a structured summary referencing upstream outputs.",
                "depends_on": ["inspect"],
                "command": "python -c \"print('done')\"",
                "inputs": {
                    "context": "${{ steps.inspect.outputs.context }}",
                },
                "outputs": ["summary:string"],
            },
        ],
        "safety_rails": dict(_DEFAULT_SAFETY_RAILS),
    }


def _validate_name(name: str) -> str | None:
    if not name:
        return "Name must not be empty."
    if "/" in name or "\\" in name or ".." in name or name.startswith("."):
        return (
            f"Invalid name {name!r}: path separators, '..', and leading '.' are not allowed."
        )
    if not _NAME_RE.match(name):
        return (
            f"Invalid name {name!r}: must start with an alphanumeric character "
            "and contain only letters, digits, '_' or '-'."
        )
    return None


def _load_json_object(path: Path) -> dict[str, Any]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise TypeError(f"Expected JSON object in {path}, got {type(raw).__name__}.")
    return raw


def _load_template_doc(
    template_ref: str,
) -> tuple[dict[str, Any], str]:
    """Load a smartscript document from a built-in starter name or file path."""
    if template_ref in _BUILTIN_STARTERS:
        source_file = _resolve_starter_file(template_ref)
        if source_file is not None:
            return _load_json_object(source_file), template_ref
        return _build_embedded_starter(template_ref), template_ref

    candidate = Path(template_ref).expanduser()
    if candidate.is_file():
        return _load_json_object(candidate), str(candidate.resolve())

    available = ", ".join(sorted(_BUILTIN_STARTERS))
    raise ValueError(
        f"Unknown template {template_ref!r}. Expected a built-in starter "
        f"({available}) or an existing .smartscript.json file path."
    )


def _adapt_doc_identity(doc: dict[str, Any], name: str) -> dict[str, Any]:
    adapted = json.loads(json.dumps(doc))
    adapted["id"] = name
    adapted["name"] = name
    return adapted


def _parse_var_entries(entries: list[str] | None) -> tuple[dict[str, str], str | None]:
    """Parse repeatable ``--var key=val`` entries into a dict."""
    parsed: dict[str, str] = {}
    for raw in entries or []:
        if not isinstance(raw, str) or "=" not in raw:
            return {}, (
                f"Invalid --var entry {raw!r}: expected 'key=val' format."
            )
        key, val = raw.split("=", 1)
        key = key.strip()
        if not key or not _VAR_KEY_RE.match(key):
            return {}, (
                f"Invalid --var key {key!r} in {raw!r}: key must start with a letter or '_' "
                "and contain only letters, digits, '_' or '-'."
            )
        parsed[key] = val
    return parsed, None


def _extract_template_parameters(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Extract normalized parameter schemas from a SmartScript document's inputs."""
    raw_inputs = doc.get("inputs")
    if not isinstance(raw_inputs, dict):
        return {}
    params: dict[str, dict[str, Any]] = {}
    for name, spec in raw_inputs.items():
        if not isinstance(name, str) or not name:
            continue
        if isinstance(spec, dict):
            params[name] = {
                "type": str(spec.get("type") or "string"),
                "required": bool(spec.get("required", False)),
                "default": spec.get("default") if "default" in spec else None,
                "description": str(spec.get("description") or ""),
            }
        else:
            params[name] = {
                "type": "string",
                "required": False,
                "default": spec,
                "description": "",
            }
    return params


def _coerce_var_value(key: str, raw: str, param_type: str) -> tuple[Any, str | None]:
    norm = param_type.strip().lower()
    if norm in ("integer", "int"):
        try:
            return int(raw), None
        except ValueError:
            return None, f"Variable '{key}' expects integer, got {raw!r}."
    if norm in ("number", "float"):
        try:
            return float(raw), None
        except ValueError:
            return None, f"Variable '{key}' expects number, got {raw!r}."
    if norm in ("boolean", "bool"):
        low = raw.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True, None
        if low in ("false", "0", "no", "off"):
            return False, None
        return None, f"Variable '{key}' expects boolean (true/false), got {raw!r}."
    return raw, None


def _prompt_for_var(
    key: str,
    *,
    description: str,
    default: Any,
    has_default: bool,
) -> tuple[str | None, str | None]:
    label = f"Value for '{key}'"
    if has_default:
        label += f" [{default}]"
    if description:
        label += f" ({description})"
    try:
        entered = input(f"{label}: ")
    except EOFError:
        if has_default:
            return str(default), None
        return None, f"EOF while prompting for required variable '{key}'."
    if not entered and has_default:
        return str(default), None
    if not entered:
        return None, f"Required variable '{key}' must not be empty."
    return entered, None


def _resolve_template_vars(
    doc: dict[str, Any],
    raw_vars: dict[str, str],
    *,
    interactive: bool,
    as_json: bool,
) -> tuple[dict[str, Any], str | None]:
    """Resolve template variables using --var overrides, defaults, or interactive prompts."""
    raw_inputs = doc.get("inputs")
    inputs_map = raw_inputs if isinstance(raw_inputs, dict) else {}
    resolved: dict[str, Any] = {}
    can_prompt = interactive or (sys.stdin.isatty() and not as_json)

    # First coerce any explicitly supplied --var values.
    for key, raw_val in raw_vars.items():
        spec = inputs_map.get(key)
        param_type = str(spec.get("type") or "string") if isinstance(spec, dict) else "string"
        coerced, err = _coerce_var_value(key, raw_val, param_type)
        if err:
            return {}, err
        resolved[key] = coerced

    missing_required: list[str] = []
    for key, spec in inputs_map.items():
        if key in resolved:
            continue
        is_dict = isinstance(spec, dict)
        is_required = bool(spec.get("required", False)) if is_dict else False
        has_default = (
            ("default" in spec and spec["default"] is not None)
            if is_dict
            else (spec is not None)
        )
        default_val = spec.get("default") if is_dict else spec
        param_type = str(spec.get("type") or "string") if is_dict else "string"
        desc = str(spec.get("description") or "") if is_dict else ""

        if interactive and is_required:
            raw_entered, prompt_err = _prompt_for_var(
                key,
                description=desc,
                default=default_val,
                has_default=has_default,
            )
            if prompt_err or raw_entered is None:
                return {}, prompt_err or f"Missing required variable '{key}'."
            coerced, err = _coerce_var_value(key, raw_entered, param_type)
            if err:
                return {}, err
            resolved[key] = coerced
        elif can_prompt and is_required and not has_default:
            raw_entered, prompt_err = _prompt_for_var(
                key,
                description=desc,
                default=default_val,
                has_default=False,
            )
            if prompt_err or raw_entered is None:
                return {}, prompt_err or f"Missing required variable '{key}'."
            coerced, err = _coerce_var_value(key, raw_entered, param_type)
            if err:
                return {}, err
            resolved[key] = coerced
        elif has_default:
            resolved[key] = default_val
        elif is_required:
            missing_required.append(key)

    if missing_required:
        joined = ", ".join(missing_required)
        return {}, (
            f"Missing required template variable(s): {joined}. "
            "Pass values with --var key=val or run with --interactive."
        )
    return resolved, None


def _substitute_input_refs(value: Any, resolved_vars: dict[str, Any]) -> Any:
    if isinstance(value, str):
        def _replace(match: re.Match[str]) -> str:
            key = match.group(1)
            if key in resolved_vars:
                return str(resolved_vars[key])
            return match.group(0)

        return _INPUT_REF_RE.sub(_replace, value)
    if isinstance(value, dict):
        return {k: _substitute_input_refs(v, resolved_vars) for k, v in value.items()}
    if isinstance(value, list):
        return [_substitute_input_refs(item, resolved_vars) for item in value]
    return value


def _apply_template_vars(
    doc: dict[str, Any],
    resolved_vars: dict[str, Any],
) -> dict[str, Any]:
    """Update input defaults and substitute ``${{ inputs.<key> }}`` placeholders."""
    if not resolved_vars:
        return doc
    adapted = json.loads(json.dumps(doc))
    inputs_map = adapted.get("inputs")
    if isinstance(inputs_map, dict):
        for key, val in resolved_vars.items():
            if key in inputs_map and isinstance(inputs_map[key], dict):
                inputs_map[key]["default"] = val
    for section in ("description", "outputs", "steps"):
        if section in adapted:
            adapted[section] = _substitute_input_refs(adapted[section], resolved_vars)
    return adapted


def _iter_step_refs(value: Any) -> list[tuple[str, str]]:
    refs: list[tuple[str, str]] = []
    if isinstance(value, str):
        for match in _STEP_OUT_REF_RE.finditer(value):
            refs.append((match.group(1), match.group(2)))
    elif isinstance(value, dict):
        for item in value.values():
            refs.extend(_iter_step_refs(item))
    elif isinstance(value, list):
        for item in value:
            refs.extend(_iter_step_refs(item))
    return refs


def _validate_smartscript_stdlib(doc: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if doc.get("schema_version") != "smartscript.v2":
        errors.append(
            f"schema_version must be 'smartscript.v2', got {doc.get('schema_version')!r}."
        )
    for field_name in ("name", "description", "version"):
        val = doc.get(field_name)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"'{field_name}' must be a non-empty string.")
    if not isinstance(doc.get("inputs"), dict):
        errors.append("'inputs' must be a JSON object.")
    outputs = doc.get("outputs")
    if not isinstance(outputs, dict):
        errors.append("'outputs' must be a JSON object.")

    steps = doc.get("steps")
    if not isinstance(steps, list) or not steps:
        errors.append("'steps' must be a non-empty list.")
        return errors

    step_ids: dict[str, dict[str, Any]] = {}
    step_outputs: dict[str, set[str]] = {}
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            errors.append(f"steps[{idx}] must be a JSON object.")
            continue
        sid = step.get("id")
        if not isinstance(sid, str) or not sid.strip():
            errors.append(f"steps[{idx}].id must be a non-empty string.")
            continue
        if sid in step_ids:
            errors.append(f"Duplicate step id {sid!r}.")
            continue
        step_ids[sid] = step
        raw_out = step.get("outputs", {})
        if isinstance(raw_out, dict):
            step_outputs[sid] = {str(k) for k in raw_out}
        elif isinstance(raw_out, list):
            parsed_ports: set[str] = set()
            for item in raw_out:
                if isinstance(item, str):
                    port_name = item.split(":", 1)[0].strip()
                    if port_name:
                        parsed_ports.add(port_name)
                elif isinstance(item, dict):
                    port_name = str(item.get("port") or item.get("name") or "").strip()
                    if port_name:
                        parsed_ports.add(port_name)
            step_outputs[sid] = parsed_ports
        else:
            errors.append(f"steps[{idx}].outputs must be an object or list.")
            step_outputs[sid] = set()

    sorter: TopologicalSorter[str] = TopologicalSorter()
    for sid, step in step_ids.items():
        deps = step.get("depends_on", [])
        if not isinstance(deps, list):
            errors.append(f"step {sid!r}: 'depends_on' must be a list.")
            continue
        valid_deps: list[str] = []
        for dep in deps:
            if not isinstance(dep, str) or dep not in step_ids:
                errors.append(
                    f"step {sid!r}: depends_on references unknown step {dep!r}."
                )
            else:
                valid_deps.append(dep)
        sorter.add(sid, *valid_deps)

    try:
        sorter.prepare()
    except CycleError as exc:
        errors.append(f"Cyclic step dependencies detected: {exc.args[1]}.")

    # Validate ${{ steps.<sid>.outputs.<port> }} references in top-level outputs
    if isinstance(outputs, dict):
        for out_key, out_val in outputs.items():
            for ref_sid, ref_port in _iter_step_refs(out_val):
                if ref_sid not in step_ids:
                    errors.append(
                        f"outputs.{out_key}: references unknown step {ref_sid!r}."
                    )
                elif ref_port not in step_outputs.get(ref_sid, set()):
                    errors.append(
                        f"outputs.{out_key}: step {ref_sid!r} does not declare output {ref_port!r}."
                    )

    # Validate references inside each step's inputs and command
    for sid, step in step_ids.items():
        for attr in ("inputs", "command"):
            if attr not in step:
                continue
            for ref_sid, ref_port in _iter_step_refs(step[attr]):
                if ref_sid not in step_ids:
                    errors.append(
                        f"step {sid!r}.{attr}: references unknown step {ref_sid!r}."
                    )
                elif ref_port not in step_outputs.get(ref_sid, set()):
                    errors.append(
                        f"step {sid!r}.{attr}: step {ref_sid!r} does not declare output {ref_port!r}."
                    )

    return errors


def _validate_with_optional_depot(doc: dict[str, Any]) -> tuple[list[str], str]:
    errors = _validate_smartscript_stdlib(doc)
    validated_with = "smartscript.v2"
    if errors:
        return errors, validated_with

    try:
        from fractalpus.depot import pipeline_uses  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001
        return errors, validated_with

    for fn_name in (
        "validate_playbook_spec",
        "validate_manifest",
        "validate_pipeline",
        "parse_uses",
        "extract_uses_specs",
    ):
        fn = getattr(pipeline_uses, fn_name, None)
        if not callable(fn):
            continue
        try:
            result = fn(doc)
            if isinstance(result, dict) and result.get("ok") is False:
                err_list = result.get("errors")
                if isinstance(err_list, list) and err_list:
                    errors.extend(str(e) for e in err_list)
                else:
                    err_msg = result.get("error") or f"depot.pipeline_uses.{fn_name} failed"
                    errors.append(str(err_msg))
                return errors, "smartscript.v2+depot.pipeline_uses"
            validated_with = "smartscript.v2+depot.pipeline_uses"
            break
        except TypeError:
            # Different callable signature; try next candidate safely.
            continue
        except Exception as exc:  # noqa: BLE001
            errors.append(f"depot.pipeline_uses.{fn_name} rejected document: {exc}")
            return errors, "smartscript.v2+depot.pipeline_uses"

    return errors, validated_with


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_pack_sha256(file_digests: list[tuple[str, str]]) -> str:
    lines = "".join(f"{rel}:{digest}\n" for rel, digest in sorted(file_digests))
    return _sha256_bytes(lines.encode("utf-8"))


def _emit_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2))


def _emit_error(
    message: str,
    *,
    as_json: bool,
    exit_code: int = 1,
    extra: dict[str, Any] | None = None,
) -> int:
    if as_json:
        payload: dict[str, Any] = {"ok": False, "error": message}
        if extra:
            payload.update(extra)
        _emit_json(payload)
    else:
        print(f"Error: {message}", file=sys.stderr)
    return exit_code


def _resolve_out_dir(args: argparse.Namespace) -> tuple[Path | None, str | None]:
    raw_out = getattr(args, "out", None)
    raw_dir = getattr(args, "dir", None)
    if raw_out and raw_dir:
        out_path = Path(raw_out).expanduser().resolve()
        dir_path = Path(raw_dir).expanduser().resolve()
        if out_path != dir_path:
            return None, (
                f"Conflicting output directories: --out={raw_out!r} and --dir={raw_dir!r}."
            )
        return out_path, None
    chosen = raw_out or raw_dir or "."
    return Path(chosen).expanduser().resolve(), None


def _cmd_list(*, as_json: bool) -> int:
    starters: list[dict[str, Any]] = []
    for name in sorted(_BUILTIN_STARTERS):
        meta = _BUILTIN_STARTERS[name]
        found = _resolve_starter_file(name)
        description = meta["description"]
        source = str(found) if found is not None else "embedded-fallback"
        exists = found is not None
        if found is not None:
            try:
                loaded = _load_json_object(found)
                if isinstance(loaded.get("description"), str) and loaded["description"].strip():
                    description = loaded["description"].strip()
            except (OSError, ValueError, TypeError) as exc:
                description = f"{meta['description']} (unreadable starter file: {exc})"
        starters.append(
            {
                "name": name,
                "description": description,
                "source": source,
                "exists": exists,
            }
        )

    if as_json:
        _emit_json({"ok": True, "kind": "list", "starters": starters})
    else:
        print("Built-in SmartScript starters:")
        for item in starters:
            status = "file" if item["exists"] else "embedded"
            print(f"  {item['name']:<24} [{status}] {item['description']}")
    return 0


def _cmd_list_templates(*, as_json: bool) -> int:
    templates: list[dict[str, Any]] = []
    for name in sorted(_BUILTIN_STARTERS):
        meta = _BUILTIN_STARTERS[name]
        found = _resolve_starter_file(name)
        source = str(found) if found is not None else "embedded-fallback"
        exists = found is not None
        doc: dict[str, Any]
        if found is not None:
            try:
                doc = _load_json_object(found)
            except (OSError, ValueError, TypeError):
                doc = _build_embedded_starter(name)
        else:
            doc = _build_embedded_starter(name)
        description = (
            doc["description"].strip()
            if isinstance(doc.get("description"), str) and doc["description"].strip()
            else meta["description"]
        )
        version = str(doc.get("version") or "1.0.0")
        raw_tags = doc.get("tags")
        tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else list(meta["tags"])
        templates.append(
            {
                "name": name,
                "description": description,
                "version": version,
                "tags": tags,
                "source": source,
                "exists": exists,
                "parameters": _extract_template_parameters(doc),
            }
        )

    if as_json:
        _emit_json({"ok": True, "kind": "list-templates", "templates": templates})
    else:
        print("Available SmartScript templates:")
        for item in templates:
            status = "file" if item["exists"] else "embedded"
            print(f"  {item['name']:<24} [{status}] {item['description']}")
            for pname, pmeta in item["parameters"].items():
                req = "required" if pmeta["required"] else "optional"
                default_info = (
                    f", default={pmeta['default']!r}"
                    if pmeta["default"] is not None
                    else ""
                )
                print(
                    f"    --var {pname}=<{pmeta['type']}> ({req}{default_info})"
                )
    return 0


def _build_pack_manifest(
    *,
    name: str,
    smartscript_filename: str,
    smartscript_sha256: str,
    description: str,
    version: str,
) -> dict[str, Any]:
    return {
        "schema_version": "depot-pack.v1",
        "name": name,
        "version": version,
        "description": description,
        "entrypoint": smartscript_filename,
        "files": [
            {
                "path": smartscript_filename,
                "sha256": smartscript_sha256,
            }
        ],
        "sha256": smartscript_sha256,
    }


def _render_json_bytes(doc: dict[str, Any]) -> bytes:
    return (json.dumps(doc, indent=2) + "\n").encode("utf-8")


def cmd_new(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    list_flag = bool(getattr(args, "list_starters", False))
    list_templates_flag = bool(getattr(args, "list_templates", False))
    interactive = bool(getattr(args, "interactive", False))
    raw_var_entries: list[str] = list(getattr(args, "vars", None) or [])
    targets: list[str] = list(getattr(args, "targets", None) or [])
    template_arg: str | None = getattr(args, "template", None)
    force = bool(getattr(args, "force", False))

    if list_templates_flag:
        return _cmd_list_templates(as_json=as_json)

    if list_flag or (len(targets) == 1 and targets[0] == "list"):
        return _cmd_list(as_json=as_json)

    parsed_vars, var_err = _parse_var_entries(raw_var_entries)
    if var_err:
        return _emit_error(var_err, as_json=as_json, exit_code=2)

    if not targets:
        return _emit_error(
            "Missing arguments. Usage: fractalpus new <playbook|smartscript|template> <name> "
            "OR fractalpus new <starter> OR fractalpus new list",
            as_json=as_json,
            exit_code=2,
        )

    # Parse positional grammar:
    # 1) 1-arg built-in starter shorthand: `fractalpus new ship-feature`
    # 2) 2-arg explicit form: `fractalpus new <playbook|smartscript|template> <name>`
    resolved_template: str | None = None
    if len(targets) == 1:
        only = targets[0]
        if only in _BUILTIN_STARTERS:
            kind = "playbook"
            name = only
            resolved_template = template_arg or only
        elif only in _SUPPORTED_KINDS:
            return _emit_error(
                f"Missing name for '{only}'. Usage: fractalpus new {only} <name>",
                as_json=as_json,
                exit_code=2,
            )
        else:
            name_err = _validate_name(only)
            if name_err:
                return _emit_error(name_err, as_json=as_json, exit_code=2)
            available = ", ".join(sorted(_BUILTIN_STARTERS))
            return _emit_error(
                f"Unknown starter {only!r}. Pass '<playbook|smartscript|template> <name>' "
                f"or one of the built-in starters: {available}.",
                as_json=as_json,
                exit_code=2,
            )
    elif len(targets) == 2:
        kind, name = targets[0], targets[1]
        if kind not in _SUPPORTED_KINDS:
            return _emit_error(
                f"Unsupported scaffold kind {kind!r}. Choose one of: {', '.join(_SUPPORTED_KINDS)}.",
                as_json=as_json,
                exit_code=2,
            )
        resolved_template = template_arg
    else:
        return _emit_error(
            f"Too many positional arguments: {targets!r}.",
            as_json=as_json,
            exit_code=2,
        )

    name_err = _validate_name(name)
    if name_err:
        return _emit_error(name_err, as_json=as_json, exit_code=2)

    out_dir, out_err = _resolve_out_dir(args)
    if out_err or out_dir is None:
        return _emit_error(out_err or "Invalid output directory.", as_json=as_json, exit_code=2)

    # Load or build the SmartScript v2 document in memory.
    used_template: str | None = None
    try:
        if resolved_template is not None:
            raw_doc, used_template = _load_template_doc(resolved_template)
            doc = _adapt_doc_identity(raw_doc, name)
        elif kind == "playbook" and name in _BUILTIN_STARTERS:
            raw_doc, used_template = _load_template_doc(name)
            doc = _adapt_doc_identity(raw_doc, name)
        else:
            doc = _build_generic_workflow(name, kind)
    except Exception as exc:  # noqa: BLE001
        return _emit_error(str(exc), as_json=as_json, exit_code=1)

    # Resolve and apply template variables (via --var, defaults, or interactive prompt).
    resolved_vars, resolve_err = _resolve_template_vars(
        doc,
        parsed_vars,
        interactive=interactive,
        as_json=as_json,
    )
    if resolve_err:
        return _emit_error(resolve_err, as_json=as_json, exit_code=2)
    doc = _apply_template_vars(doc, resolved_vars)

    # Validate in memory BEFORE touching disk.
    validation_errors, validated_with = _validate_with_optional_depot(doc)
    if validation_errors:
        return _emit_error(
            "Validation failed: " + "; ".join(validation_errors),
            as_json=as_json,
            exit_code=1,
        )

    # Prepare planned file outputs.
    smartscript_bytes = _render_json_bytes(doc)
    smartscript_sha = _sha256_bytes(smartscript_bytes)
    planned_writes: list[tuple[Path, bytes]] = []
    if kind in ("playbook", "smartscript"):
        target_path = out_dir / f"{name}.smartscript.json"
        planned_writes.append((target_path, smartscript_bytes))
    else:
        pack_dir = out_dir / name
        ss_filename = f"{name}.smartscript.json"
        ss_path = pack_dir / ss_filename
        manifest = _build_pack_manifest(
            name=name,
            smartscript_filename=ss_filename,
            smartscript_sha256=smartscript_sha,
            description=str(doc.get("description", "")),
            version=str(doc.get("version", "1.0.0")),
        )
        manifest_path = pack_dir / "pack.json"
        planned_writes.append((ss_path, smartscript_bytes))
        planned_writes.append((manifest_path, _render_json_bytes(manifest)))

    # Check ALL target paths before writing any file.
    existing = [str(path) for path, _ in planned_writes if path.exists()]
    if existing and not force:
        joined = ", ".join(existing)
        return _emit_error(
            f"Refusing to overwrite existing file(s): {joined}. Re-run with --force to overwrite.",
            as_json=as_json,
            exit_code=1,
            extra={"existing_files": existing},
        )

    try:
        file_digests: list[tuple[str, str]] = []
        written_files: list[str] = []
        for path, data in planned_writes:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            written_files.append(str(path))
            rel = path.name if kind != "template" else f"{name}/{path.name}"
            file_digests.append((rel, _sha256_bytes(data)))
    except OSError as exc:
        return _emit_error(f"Failed to write scaffold files: {exc}", as_json=as_json, exit_code=1)

    digest = (
        smartscript_sha
        if len(planned_writes) == 1
        else _canonical_pack_sha256(file_digests)
    )

    if as_json:
        payload: dict[str, Any] = {
            "ok": True,
            "kind": kind,
            "name": name,
            "files": written_files,
            "sha256": digest,
            "template": used_template,
            "validated_with": validated_with,
        }
        if resolved_vars:
            payload["vars"] = resolved_vars
        _emit_json(payload)
    else:
        print(f"Scaffolded {kind} '{name}' ({validated_with}):")
        for fpath in written_files:
            print(f"  {fpath}")
        print(f"sha256: {digest}")
    return 0


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_new = subparsers.add_parser(
        "new",
        help="Scaffold runnable SmartScript playbooks, workflows, or depot pack templates.",
        epilog=(
            "Examples:\n"
            "  fractalpus new list --json\n"
            "  fractalpus new ship-feature --out ./out\n"
            "  fractalpus new playbook my-flow --template ship-feature --out ./out\n"
            "  fractalpus new smartscript my-flow --out ./out\n"
            "  fractalpus new template my-pack --out ./out\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_new.add_argument(
        "targets",
        nargs="*",
        metavar="ARG",
        help=(
            "'list', a built-in starter name (e.g. ship-feature), "
            "or '<playbook|smartscript|template> <name>'."
        ),
    )
    p_new.add_argument(
        "--list",
        dest="list_starters",
        action="store_true",
        help="List all built-in starter playbooks and exit.",
    )
    p_new.add_argument(
        "--list-templates",
        dest="list_templates",
        action="store_true",
        help="List available templates with descriptions and parameter schemas.",
    )
    p_new.add_argument(
        "--out",
        "--output",
        dest="out",
        default=None,
        help="Output directory for scaffolded files (default: current directory).",
    )
    p_new.add_argument(
        "--dir",
        default=None,
        help="Alias for --out.",
    )
    p_new.add_argument(
        "--template",
        default=None,
        help="Built-in starter name or path to an existing .smartscript.json template.",
    )
    p_new.add_argument(
        "--var",
        dest="vars",
        action="append",
        default=[],
        metavar="KEY=VAL",
        help="Template variable override in key=val format (repeatable).",
    )
    p_new.add_argument(
        "--interactive",
        action="store_true",
        help="Prompt interactively for missing required template variables.",
    )
    p_new.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing target file(s).",
    )
    p_new.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    p_new.set_defaults(func=cmd_new)
    return p_new


COMMAND_SPEC = CommandSpec(
    name="new",
    help="Scaffold runnable SmartScript playbooks, workflows, or depot pack templates.",
    register_parser=register_parser,
    handler=cmd_new,
    group="smartscripts",
    passthrough=False,
)
