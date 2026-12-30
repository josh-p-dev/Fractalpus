"""Milestone CRUD, GitHub Projects v2 sync, and deterministic Mermaid roadmap export.

All external GitHub calls use pure argv lists (no ``shell=True``) and pass JSON
payloads via stdin (``--input -``) so shell metacharacters such as ``$0.00``,
``$env``, or ``$F$-gate`` are never interpolated or swallowed.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

__all__ = [
    "ProjectScopeError",
    "run_gh",
    "read_text_arg",
    "list_milestones",
    "find_milestone",
    "create_milestone",
    "close_milestone",
    "assign_milestone",
    "sync_project_v2",
    "render_roadmap_markdown",
    "export_roadmap",
    "filter_claimable_tickets",
    "list_claimable_tickets",
    "load_offline_board_cache",
    "LIVING_ROADMAP_MILESTONES",
    "render_living_roadmap_block",
]

GhRunner = Callable[..., str]

_SCOPE_ERROR_PATTERNS = (
    "insufficient_scopes",
    "read:project",
    "project scope",
    "scope not granted",
    "requires one of the following scopes",
    "missing required scope",
)


class ProjectScopeError(RuntimeError):
    """Raised when the ``gh`` token lacks the ``project`` OAuth scope."""

    missing_scope: str = "project"
    remediation: str = "gh auth refresh -s project"

    def __init__(self, message: str = "Missing required GitHub OAuth scope: project") -> None:
        super().__init__(message)
        self.missing_scope = "project"
        self.remediation = "gh auth refresh -s project"


def run_gh(args: list[str], stdin_text: str | None = None) -> str:
    """Execute ``gh`` with an argv list and optional UTF-8 stdin text.

    Never uses ``shell=True``. Raises ``RuntimeError`` on non-zero exit status.
    """
    proc = subprocess.run(
        ["gh", *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"gh {' '.join(args[:3])} failed (exit {proc.returncode}): {detail}")
    return proc.stdout


def _call_runner(
    runner: GhRunner | None,
    args: list[str],
    stdin_text: str | None = None,
) -> str:
    fn = runner if runner is not None else run_gh
    if stdin_text is None:
        try:
            return fn(args)
        except TypeError:
            return fn(args, None)
    return fn(args, stdin_text)


def read_text_arg(
    value: str | None,
    file_path: str | None,
    *,
    label: str,
) -> str:
    """Read a text argument from a literal string, file path, or ``-`` stdin.

    Uses ``utf-8-sig`` when reading from files so UTF-8 BOMs are stripped cleanly.
    Raises ``ValueError`` if neither or both of ``value`` and ``file_path`` are given.
    """
    has_value = value is not None
    has_file = file_path is not None
    if has_value and has_file:
        raise ValueError(f"Provide either {label} or {label} file, not both.")
    if not has_value and not has_file:
        raise ValueError(f"Missing required {label} (literal value, file path, or '-').")

    if has_file:
        assert file_path is not None
        if file_path == "-":
            raw = sys.stdin.read()
            return raw.lstrip("\ufeff")
        return Path(file_path).read_text(encoding="utf-8-sig")

    assert value is not None
    if value == "-":
        raw = sys.stdin.read()
        return raw.lstrip("\ufeff")
    return value


def _parse_json_list(raw: str, *, context: str) -> list[dict[str, Any]]:
    text = raw.strip()
    if not text:
        return []
    parsed = json.loads(text)
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    raise ValueError(f"Expected JSON list for {context}, got {type(parsed).__name__}.")


def _parse_json_dict(raw: str, *, context: str) -> dict[str, Any]:
    text = raw.strip()
    if not text:
        raise ValueError(f"Empty JSON response for {context}.")
    parsed = json.loads(text)
    if isinstance(parsed, dict):
        return parsed
    raise ValueError(f"Expected JSON object for {context}, got {type(parsed).__name__}.")


def list_milestones(
    repo: str,
    *,
    state: str = "open",
    runner: GhRunner | None = None,
) -> list[dict[str, Any]]:
    """List milestones for ``repo`` filtered by ``state`` (``open``, ``closed``, ``all``)."""
    raw = _call_runner(
        runner,
        ["api", f"repos/{repo}/milestones?state={state}&per_page=100"],
    )
    return _parse_json_list(raw, context=f"{repo} milestones")


def find_milestone(
    repo: str,
    *,
    number: int | None = None,
    title: str | None = None,
    runner: GhRunner | None = None,
) -> dict[str, Any]:
    """Find a milestone in ``repo`` (searching ``state=all``) by number or exact title."""
    if number is None and title is None:
        raise ValueError("Specify either number or title to find a milestone.")
    if number is not None and title is not None:
        raise ValueError("Specify either number or title, not both.")

    milestones = list_milestones(repo, state="all", runner=runner)
    if number is not None:
        matches = [m for m in milestones if m.get("number") == number]
        if not matches:
            raise ValueError(f"Milestone #{number} not found in {repo}.")
        return matches[0]

    assert title is not None
    matches = [m for m in milestones if m.get("title") == title]
    if not matches:
        raise ValueError(f"Milestone {title!r} not found in {repo}.")
    if len(matches) > 1:
        nums = ", ".join(f"#{m.get('number')}" for m in matches)
        raise ValueError(f"Ambiguous milestone title {title!r} in {repo}: matched {nums}.")
    return matches[0]


def create_milestone(
    repo: str,
    *,
    title: str,
    description: str = "",
    due_on: str | None = None,
    runner: GhRunner | None = None,
) -> dict[str, Any]:
    """Create a milestone in ``repo`` via ``--input -`` JSON stdin."""
    payload: dict[str, Any] = {
        "title": title,
        "description": description,
    }
    if due_on is not None:
        payload["due_on"] = due_on

    raw = _call_runner(
        runner,
        ["api", "--method", "POST", f"repos/{repo}/milestones", "--input", "-"],
        json.dumps(payload),
    )
    return _parse_json_dict(raw, context=f"create milestone {title!r}")


def close_milestone(
    repo: str,
    *,
    number: int | None = None,
    title: str | None = None,
    runner: GhRunner | None = None,
) -> dict[str, Any]:
    """Close a milestone in ``repo`` by number or exact title."""
    target_number = number
    if target_number is None:
        ms = find_milestone(repo, title=title, runner=runner)
        target_number = int(ms["number"])

    payload = {"state": "closed"}
    raw = _call_runner(
        runner,
        ["api", "--method", "PATCH", f"repos/{repo}/milestones/{target_number}", "--input", "-"],
        json.dumps(payload),
    )
    return _parse_json_dict(raw, context=f"close milestone #{target_number}")


def assign_milestone(
    repo: str,
    *,
    issue_number: int,
    number: int | None = None,
    title: str | None = None,
    runner: GhRunner | None = None,
) -> dict[str, Any]:
    """Assign an issue to a milestone resolved by number or exact title."""
    target_number = number
    if target_number is None:
        ms = find_milestone(repo, title=title, runner=runner)
        target_number = int(ms["number"])

    payload = {"milestone": target_number}
    raw = _call_runner(
        runner,
        ["api", "--method", "PATCH", f"repos/{repo}/issues/{issue_number}", "--input", "-"],
        json.dumps(payload),
    )
    return _parse_json_dict(raw, context=f"assign issue #{issue_number} to milestone #{target_number}")


def _is_project_scope_error(message: str) -> bool:
    lowered = message.lower()
    return any(pattern in lowered for pattern in _SCOPE_ERROR_PATTERNS)


def _scope_error_result(message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "missing_scope": ProjectScopeError.missing_scope,
        "remediation": ProjectScopeError.remediation,
        "error": message,
    }


def _extract_label_names(issue: dict[str, Any]) -> list[str]:
    labels = issue.get("labels") or []
    names: list[str] = []
    for lbl in labels:
        if isinstance(lbl, str):
            names.append(lbl)
        elif isinstance(lbl, dict) and isinstance(lbl.get("name"), str):
            names.append(lbl["name"])
    return names


def _extract_status_label(issue: dict[str, Any]) -> str | None:
    for name in _extract_label_names(issue):
        if name.startswith("status:"):
            return name.split(":", 1)[1].strip()
    return None


def _normalize_status_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def sync_project_v2(
    repo: str,
    *,
    project_number: int,
    owner: str | None = None,
    dry_run: bool = False,
    runner: GhRunner | None = None,
) -> dict[str, Any]:
    """Synchronize open milestones, epics, and issues into a GitHub Project v2.

    Returns a structured dict with ``ok: False`` and ``missing_scope: "project"``
    when the ``gh`` token lacks the required ``project`` OAuth scope.
    """
    resolved_owner = owner if owner else repo.split("/", 1)[0]

    # Fetch live open milestones and issues.
    milestones = list_milestones(repo, state="open", runner=runner)
    issues_raw = _call_runner(
        runner,
        [
            "issue",
            "list",
            "-R",
            repo,
            "--state",
            "open",
            "--paginate",
            "--json",
            "id,number,title,state,labels,milestone,url",
        ],
    )
    issues = _parse_json_list(issues_raw, context=f"{repo} open issues")

    # Query Project v2 metadata, fields, and existing items via GraphQL.
    query = """
query($owner: String!, $number: Int!, $fieldsCursor: String, $itemsCursor: String) {
  user(login: $owner) {
    projectV2(number: $number) {
      id
      title
      fields(first: 100, after: $fieldsCursor) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          ... on ProjectV2SingleSelectField {
            id
            name
            options {
              id
              name
            }
          }
        }
      }
      items(first: 100, after: $itemsCursor) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          id
          content {
            ... on Issue {
              id
              number
            }
          }
          fieldValues(first: 10) {
            nodes {
              ... on ProjectV2ItemFieldSingleSelectValue {
                name
                field {
                  ... on ProjectV2SingleSelectField {
                    name
                  }
                }
              }
            }
          }
        }
      }
    }
  }
  organization(login: $owner) {
    projectV2(number: $number) {
      id
      title
      fields(first: 100, after: $fieldsCursor) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          ... on ProjectV2SingleSelectField {
            id
            name
            options {
              id
              name
            }
          }
        }
      }
      items(first: 100, after: $itemsCursor) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          id
          content {
            ... on Issue {
              id
              number
            }
          }
          fieldValues(first: 10) {
            nodes {
              ... on ProjectV2ItemFieldSingleSelectValue {
                name
                field {
                  ... on ProjectV2SingleSelectField {
                    name
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}
""".strip()
    gql_payload = {
        "query": query,
        "variables": {
            "owner": resolved_owner,
            "number": project_number,
            "fieldsCursor": None,
            "itemsCursor": None,
        },
    }
    try:
        gql_raw = _call_runner(
            runner,
            ["api", "graphql", "--input", "-"],
            json.dumps(gql_payload),
        )
    except RuntimeError as exc:
        msg = str(exc)
        if _is_project_scope_error(msg):
            return _scope_error_result(msg)
        raise

    gql_data = _parse_json_dict(gql_raw, context="project v2 query")
    data = gql_data.get("data") or {}
    if not isinstance(data, dict):
        data = {}
    user_proj = (data.get("user") or {}).get("projectV2")
    org_proj = (data.get("organization") or {}).get("projectV2")
    project = org_proj or user_proj

    errors = gql_data.get("errors")
    if isinstance(errors, list) and errors:
        error_messages = [
            str(err.get("message") or err) if isinstance(err, dict) else str(err)
            for err in errors
        ]
        combined = "; ".join(error_messages)
        if _is_project_scope_error(combined):
            return _scope_error_result(combined)
        if isinstance(project, dict):
            # When querying both user(login:) and organization(login:), GraphQL
            # returns a partial error for whichever branch did not match.
            non_resolution_errors = [
                msg
                for msg in error_messages
                if "could not resolve to an organization" not in msg.lower()
                and "could not resolve to a user" not in msg.lower()
            ]
            if non_resolution_errors:
                return {
                    "ok": False,
                    "error": "; ".join(non_resolution_errors),
                }
        else:
            return {
                "ok": False,
                "error": combined,
            }

    if not isinstance(project, dict):
        return {
            "ok": False,
            "error": f"Project v2 #{project_number} not found for owner {resolved_owner!r}.",
        }

    project_id = project.get("id")
    all_fields: list[Any] = list(((project.get("fields") or {}).get("nodes")) or [])
    fields_page = (project.get("fields") or {}).get("pageInfo") or {}
    fields_has_next = bool(fields_page.get("hasNextPage"))
    fields_cursor = fields_page.get("endCursor")
    while fields_has_next and fields_cursor and project_id:
        fields_page_query = """
query($projectId: ID!, $fieldsCursor: String) {
  node(id: $projectId) {
    ... on ProjectV2 {
      fields(first: 100, after: $fieldsCursor) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          ... on ProjectV2SingleSelectField {
            id
            name
            options {
              id
              name
            }
          }
        }
      }
    }
  }
}
""".strip()
        page_raw = _call_runner(
            runner,
            ["api", "graphql", "--input", "-"],
            json.dumps(
                {
                    "query": fields_page_query,
                    "variables": {"projectId": project_id, "fieldsCursor": fields_cursor},
                }
            ),
        )
        page_data = _parse_json_dict(page_raw, context="project v2 fields page")
        node_fields = ((page_data.get("data") or {}).get("node") or {}).get("fields") or {}
        all_fields.extend(node_fields.get("nodes") or [])
        next_page = node_fields.get("pageInfo") or {}
        next_cursor = next_page.get("endCursor")
        fields_has_next = bool(next_page.get("hasNextPage")) and next_cursor != fields_cursor
        fields_cursor = next_cursor

    existing_items: list[Any] = list(((project.get("items") or {}).get("nodes")) or [])
    items_page = (project.get("items") or {}).get("pageInfo") or {}
    items_has_next = bool(items_page.get("hasNextPage"))
    items_cursor = items_page.get("endCursor")
    while items_has_next and items_cursor and project_id:
        items_page_query = """
query($projectId: ID!, $itemsCursor: String) {
  node(id: $projectId) {
    ... on ProjectV2 {
      items(first: 100, after: $itemsCursor) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          id
          content {
            ... on Issue {
              id
              number
            }
          }
          fieldValues(first: 10) {
            nodes {
              ... on ProjectV2ItemFieldSingleSelectValue {
                name
                field {
                  ... on ProjectV2SingleSelectField {
                    name
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}
""".strip()
        page_raw = _call_runner(
            runner,
            ["api", "graphql", "--input", "-"],
            json.dumps(
                {
                    "query": items_page_query,
                    "variables": {"projectId": project_id, "itemsCursor": items_cursor},
                }
            ),
        )
        page_data = _parse_json_dict(page_raw, context="project v2 items page")
        node_items = ((page_data.get("data") or {}).get("node") or {}).get("items") or {}
        existing_items.extend(node_items.get("nodes") or [])
        next_page = node_items.get("pageInfo") or {}
        next_cursor = next_page.get("endCursor")
        items_has_next = bool(next_page.get("hasNextPage")) and next_cursor != items_cursor
        items_cursor = next_cursor

    # Map existing (issue_number, project_v2_id) / (content_id, project_v2_id) -> project item metadata.
    pid_key = str(project_id or "")
    existing_by_number: dict[tuple[int, str], dict[str, Any]] = {}
    existing_by_content_id: dict[tuple[str, str], dict[str, Any]] = {}
    for item in existing_items:
        if not isinstance(item, dict):
            continue
        content = item.get("content") or {}
        if isinstance(content.get("number"), int):
            existing_by_number[(content["number"], pid_key)] = item
        if isinstance(content.get("id"), str):
            existing_by_content_id[(content["id"], pid_key)] = item

    # Locate optional Status single-select field and option map.
    status_field_id: str | None = None
    status_options: dict[str, dict[str, str]] = {}
    for field in all_fields:
        if not isinstance(field, dict):
            continue
        if str(field.get("name") or "").lower() == "status" and field.get("id"):
            status_field_id = str(field["id"])
            for opt in field.get("options") or []:
                if isinstance(opt, dict) and opt.get("id") and opt.get("name"):
                    status_options[_normalize_status_key(str(opt["name"]))] = {
                        "id": str(opt["id"]),
                        "name": str(opt["name"]),
                    }
            break

    planned_additions: list[dict[str, Any]] = []
    planned_status_updates: list[dict[str, Any]] = []
    seen_issue_keys: set[tuple[int, str]] = set()
    seen_content_keys: set[tuple[str, str]] = set()

    for issue in sorted(issues, key=lambda i: int(i.get("number") or 0)):
        num = issue.get("number")
        content_id = issue.get("id")
        if not isinstance(num, int):
            continue
        num_key = (num, pid_key)
        cid_key = (content_id, pid_key) if isinstance(content_id, str) else None
        if num_key in seen_issue_keys or (cid_key is not None and cid_key in seen_content_keys):
            continue
        seen_issue_keys.add(num_key)
        if cid_key is not None:
            seen_content_keys.add(cid_key)

        existing = existing_by_number.get(num_key) or (
            existing_by_content_id.get(cid_key) if cid_key is not None else None
        )
        if existing is None:
            planned_additions.append(
                {
                    "number": num,
                    "title": issue.get("title", ""),
                    "content_id": content_id,
                    "labels": _extract_label_names(issue),
                }
            )
            continue

        if status_field_id and status_options:
            status_label = _extract_status_label(issue)
            if status_label:
                desired_opt = status_options.get(_normalize_status_key(status_label))
                if desired_opt:
                    current_status = None
                    for fv in ((existing.get("fieldValues") or {}).get("nodes")) or []:
                        if not isinstance(fv, dict):
                            continue
                        field_name = str(((fv.get("field") or {}).get("name")) or "").lower()
                        if field_name == "status":
                            current_status = fv.get("name")
                            break
                    if current_status != desired_opt["name"] and existing.get("id"):
                        planned_status_updates.append(
                            {
                                "number": num,
                                "item_id": existing["id"],
                                "field_id": status_field_id,
                                "option_id": desired_opt["id"],
                                "from": current_status,
                                "to": desired_opt["name"],
                            }
                        )

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "owner": resolved_owner,
            "project_number": project_number,
            "project_id": project_id,
            "milestones_count": len(milestones),
            "existing_count": len(existing_items),
            "planned_additions": planned_additions,
            "planned_status_updates": planned_status_updates,
        }

    added_count = 0
    updated_count = 0

    add_mutation = """
mutation($projectId: ID!, $contentId: ID!) {
  addProjectV2ItemById(input: {projectId: $projectId, contentId: $contentId}) {
    item {
      id
    }
  }
}
""".strip()
    for addition in planned_additions:
        cid = addition.get("content_id")
        if not project_id or not cid:
            continue
        _call_runner(
            runner,
            ["api", "graphql", "--input", "-"],
            json.dumps(
                {
                    "query": add_mutation,
                    "variables": {"projectId": project_id, "contentId": cid},
                }
            ),
        )
        added_count += 1

    update_mutation = """
mutation($projectId: ID!, $itemId: ID!, $fieldId: ID!, $optionId: String!) {
  updateProjectV2ItemFieldValue(
    input: {
      projectId: $projectId
      itemId: $itemId
      fieldId: $fieldId
      value: {singleSelectOptionId: $optionId}
    }
  ) {
    projectV2Item {
      id
    }
  }
}
""".strip()
    for update in planned_status_updates:
        if not project_id:
            continue
        _call_runner(
            runner,
            ["api", "graphql", "--input", "-"],
            json.dumps(
                {
                    "query": update_mutation,
                    "variables": {
                        "projectId": project_id,
                        "itemId": update["item_id"],
                        "fieldId": update["field_id"],
                        "optionId": update["option_id"],
                    },
                }
            ),
        )
        updated_count += 1

    return {
        "ok": True,
        "dry_run": False,
        "owner": resolved_owner,
        "project_number": project_number,
        "project_id": project_id,
        "milestones_count": len(milestones),
        "existing_count": len(existing_items),
        "planned_additions": planned_additions,
        "planned_status_updates": planned_status_updates,
        "added_count": added_count,
        "updated_count": updated_count,
    }


def _sanitize_mermaid_label(text: str) -> str:
    """Sanitize a label so it is safe inside Mermaid ``id["..."]`` quotes."""
    cleaned = re.sub(r"<[^>]*>", "", str(text))
    cleaned = cleaned.replace("\r", " ").replace("\n", " ")
    cleaned = cleaned.replace('"', "'")
    cleaned = cleaned.replace("[", "(").replace("]", ")")
    cleaned = cleaned.replace("<", "").replace(">", "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _format_issue_link(issue: dict[str, Any]) -> str:
    num = issue.get("number")
    url = issue.get("url")
    if isinstance(url, str) and url.startswith(("http://", "https://")):
        return f"[#{num}]({url})"
    return f"#{num}"


def _milestone_completion_pct(open_count: int, closed_count: int) -> str:
    total = open_count + closed_count
    if total == 0:
        return "0%"
    pct = round((closed_count / total) * 100)
    return f"{pct}%"


def render_roadmap_markdown(
    repo: str,
    *,
    milestones: list[dict[str, Any]],
    issues: list[dict[str, Any]],
) -> str:
    """Render a deterministic, zero-leakage Markdown roadmap with Mermaid flowchart."""
    sorted_milestones = sorted(
        milestones,
        key=lambda m: (int(m.get("number") or 0), str(m.get("title") or "")),
    )
    sorted_issues = sorted(
        issues,
        key=lambda i: int(i.get("number") or 0),
    )

    lines: list[str] = [
        f"# Roadmap — `{repo}`",
        "",
        "## Milestone Progress",
        "",
        "| Milestone | State | Open | Closed | Completion % |",
        "| --- | --- | ---: | ---: | ---: |",
    ]

    if sorted_milestones:
        for ms in sorted_milestones:
            title = str(ms.get("title") or f"Milestone #{ms.get('number')}").replace("|", "\\|")
            state = str(ms.get("state") or "open")
            open_count = int(ms.get("open_issues") or 0)
            closed_count = int(ms.get("closed_issues") or 0)
            pct = _milestone_completion_pct(open_count, closed_count)
            lines.append(f"| {title} | {state} | {open_count} | {closed_count} | {pct} |")
    else:
        lines.append("| (none) | - | 0 | 0 | 0% |")

    mega_epics: list[dict[str, Any]] = []
    epics: list[dict[str, Any]] = []
    sub_issues: list[dict[str, Any]] = []
    for issue in sorted_issues:
        labels = set(_extract_label_names(issue))
        if "type:mega-epic" in labels:
            mega_epics.append(issue)
        elif "type:epic" in labels:
            epics.append(issue)
        else:
            sub_issues.append(issue)

    lines.extend(["", "## Roadmap Graph", "", "```mermaid", "flowchart LR"])

    for ms in sorted_milestones:
        ms_num = int(ms.get("number") or 0)
        ms_label = _sanitize_mermaid_label(
            f"M{ms_num}: {ms.get('title') or f'Milestone {ms_num}'}"
        )
        lines.append(f'    M{ms_num}["{ms_label}"]')

    for issue in sorted_issues:
        num = int(issue.get("number") or 0)
        issue_label = _sanitize_mermaid_label(f"#{num}: {issue.get('title') or ''}")
        lines.append(f'    I{num}["{issue_label}"]')
        ms_ref = issue.get("milestone")
        if isinstance(ms_ref, dict) and isinstance(ms_ref.get("number"), int):
            lines.append(f"    M{ms_ref['number']} --> I{num}")

    if not sorted_milestones and not sorted_issues:
        lines.append('    EMPTY["No milestones or issues"]')

    lines.extend(["```", "", "## Hierarchy", ""])

    def _render_group(heading: str, items: list[dict[str, Any]]) -> None:
        lines.append(f"### {heading}")
        lines.append("")
        if not items:
            lines.append("- (none)")
            lines.append("")
            return
        for item in items:
            link = _format_issue_link(item)
            title = str(item.get("title") or "").strip()
            status_labels = [lbl for lbl in _extract_label_names(item) if lbl.startswith("status:")]
            suffix = f" ({', '.join(sorted(status_labels))})" if status_labels else ""
            lines.append(f"- {link} {title}{suffix}")
        lines.append("")

    _render_group("Mega-Epics", mega_epics)
    _render_group("Epics", epics)
    _render_group("Sub-Issues", sub_issues)

    return "\n".join(lines).rstrip() + "\n"


def export_roadmap(
    repo: str,
    *,
    out_path: str | Path = "docs/ROADMAP.md",
    check: bool = False,
    runner: GhRunner | None = None,
) -> dict[str, Any]:
    """Export deterministic roadmap Markdown or check an existing file for drift."""
    milestones = list_milestones(repo, state="all", runner=runner)
    issues_raw = _call_runner(
        runner,
        [
            "issue",
            "list",
            "-R",
            repo,
            "--state",
            "all",
            "--paginate",
            "--json",
            "number,title,state,labels,milestone,url,body",
        ],
    )
    issues = _parse_json_list(issues_raw, context=f"{repo} all issues")
    rendered = render_roadmap_markdown(repo, milestones=milestones, issues=issues)

    path = Path(out_path)
    if check:
        if not path.exists():
            return {
                "repo": repo,
                "out_path": str(out_path),
                "in_sync": False,
                "exists": False,
                "reason": "missing",
            }
        existing = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        in_sync = existing == rendered
        return {
            "repo": repo,
            "out_path": str(out_path),
            "in_sync": in_sync,
            "exists": True,
            "reason": "ok" if in_sync else "drift",
        }

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(rendered)

    return {
        "repo": repo,
        "out_path": str(out_path),
        "written": True,
        "bytes": len(rendered.encode("utf-8")),
        "milestones": len(milestones),
        "issues": len(issues),
    }


def _extract_label_names(labels: Any) -> list[str]:
    if not labels:
        return []
    names: list[str] = []
    for lb in labels:
        raw = lb.get("name") if isinstance(lb, Mapping) else lb
        if isinstance(raw, str):
            stripped = raw.strip().lower()
            if stripped:
                names.append(stripped)
    return names


def filter_claimable_tickets(
    issues: Iterable[Mapping[str, Any]],
    *,
    label: str = "good-first-swarm",
    include_in_progress: bool = False,
) -> list[dict[str, Any]]:
    """Filter GitHub issues to claimable contributor tickets sorted by number."""
    required_label = label.strip().lower()
    claimable: list[dict[str, Any]] = []

    for issue in issues:
        state = issue.get("state")
        if state is not None and str(state).strip().upper() == "CLOSED":
            continue

        label_names = _extract_label_names(issue.get("labels"))
        if required_label and required_label not in label_names:
            continue

        if any(lbl in ("type:epic", "type:mega-epic") for lbl in label_names):
            continue

        if any(
            lbl == "status:in-review"
            or lbl == "status:blocked"
            or lbl.startswith("status:blocked-")
            for lbl in label_names
        ):
            continue

        if not include_in_progress and "status:in-progress" in label_names:
            continue

        claimable.append(dict(issue))

    claimable.sort(key=lambda item: int(item.get("number", 0) or 0))
    return claimable


def list_claimable_tickets(
    repo: str,
    *,
    label: str = "good-first-swarm",
    include_in_progress: bool = False,
    runner: GhRunner | None = None,
) -> list[dict[str, Any]]:
    """Fetch open issues from GitHub and return filtered claimable tickets."""
    raw = _call_runner(
        runner,
        [
            "issue",
            "list",
            "-R",
            repo,
            "--state",
            "open",
            "--paginate",
            "--json",
            "number,title,state,labels,milestone,url,body",
        ],
    )
    issues = _parse_json_list(raw, context=f"{repo} claimable issues")
    return filter_claimable_tickets(
        issues,
        label=label,
        include_in_progress=include_in_progress,
    )


def load_offline_board_cache(
    repo_root: Path | None = None,
    *,
    cache_path: Path | None = None,
    max_bytes: int = 2 * 1024 * 1024,
) -> dict[str, Any]:
    """Load optional offline board audit cache without network or subprocess calls.

    Reads ``cache_path`` (defaulting to ``<repo_root or cwd>/.ops/board_audit_cache.json``)
    and returns a normalized dict. Missing, corrupt, oversized, or malformed files
    gracefully fall back to an empty payload with ``ok: False``.
    """
    base = Path(repo_root) if repo_root is not None else Path.cwd()
    target = Path(cache_path) if cache_path is not None else (base / ".ops" / "board_audit_cache.json")

    def _empty(reason: str) -> dict[str, Any]:
        return {
            "ok": False,
            "available": False,
            "path": str(target),
            "reason": reason,
            "generated_at": None,
            "issues": [],
            "milestones": [],
            "dropped_entries": 0,
        }

    try:
        if not target.is_file():
            return _empty("missing")
        if max_bytes > 0 and target.stat().st_size > max_bytes:
            return _empty("oversized")
        raw = target.read_text(encoding="utf-8-sig")
    except OSError:
        return _empty("read_error")

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return _empty("invalid_json")

    if not isinstance(payload, dict):
        return _empty("invalid_schema")

    dropped = 0
    raw_issues = payload.get("issues", [])
    issues: list[dict[str, Any]] = []
    if isinstance(raw_issues, list):
        for item in raw_issues:
            if isinstance(item, dict):
                issues.append(dict(item))
            else:
                dropped += 1
    elif raw_issues is not None:
        dropped += 1

    raw_milestones = payload.get("milestones", [])
    milestones: list[dict[str, Any]] = []
    if isinstance(raw_milestones, list):
        for item in raw_milestones:
            if isinstance(item, dict):
                milestones.append(dict(item))
            else:
                dropped += 1
    elif raw_milestones is not None:
        dropped += 1

    generated_at = payload.get("generated_at")
    if not isinstance(generated_at, str):
        generated_at = None

    return {
        "ok": True,
        "available": True,
        "path": str(target),
        "reason": "ok",
        "generated_at": generated_at,
        "issues": issues,
        "milestones": milestones,
        "dropped_entries": dropped,
    }


LIVING_ROADMAP_MILESTONES: tuple[dict[str, str], ...] = (
    {
        "id": "M330",
        "version": "v3.3.0",
        "title": "Sleep Consolidation, RepoGraph & Living Docs Parity",
        "default_status": "shipped/current",
        "scope": (
            "Sleep Consolidation & Living Brain, RepoGraph Co-Change Disjoint Wave Planner "
            "& Box-A/Box-Z Patch Tournament, Auto-Ghost Hands Visual PR Gate, Unlimited Parallelism "
            "(#unlimited / null default), Living Docs Auto-Sync & Fail-Closed Parity"
        ),
        "epic": "Living Docs Auto-Sync & Fail-Closed Parity",
    },
    {
        "id": "M340",
        "version": "v3.4.0",
        "title": "Project Ghost Hands",
        "default_status": "planned",
        "scope": (
            "3-tier Windows HDESK + Watchable Virtual Desktops + Dual-Mode Real Chrome/Edge "
            "Swarm Bridge + Hard Privacy Rail (private local captures only; public repo "
            "contains approved synthetic artwork/SVGs only)"
        ),
        "epic": "Project Ghost Hands",
    },
    {
        "id": "M350",
        "version": "v3.5.0",
        "title": "Procedural Cerebellum",
        "default_status": "planned",
        "scope": (
            "Trajectory compilation to `<50ms` `$0` local SmartScripts + hosted `jev-1.16.0` "
            "API Vision drift self-healer (`https://api.typesafe.ai`, strictly optional with "
            "deterministic offline parity)"
        ),
        "epic": "Procedural Cerebellum",
    },
    {
        "id": "M360",
        "version": "v3.6.0",
        "title": "Multi-App Swarm Choreography",
        "default_status": "planned",
        "scope": (
            "Multi-App Swarm Choreography & Cross-Desktop Stigmergic State Bus"
        ),
        "epic": "Multi-App Swarm Choreography & Cross-Desktop Stigmergic State Bus",
    },
    {
        "id": "M370",
        "version": "v3.7.0+",
        "title": "Multi-Domain Holdout Arena Self-Evolution",
        "default_status": "planned",
        "scope": (
            "Multi-Domain Holdout Arena Self-Evolution with falsification gates and "
            "regression-checked promotion"
        ),
        "epic": "Multi-Domain Holdout Arena Self-Evolution",
    },
)


def _normalize_semver_label(version: str) -> str:
    """Normalize a SemVer string by stripping whitespace and a leading ``v``/``V``."""
    raw = str(version or "").strip()
    if raw.startswith(("v", "V")):
        raw = raw[1:].strip()
    return raw or "0.0.0"


def _parse_semver_core(version: str) -> tuple[int, int, int] | None:
    """Extract the leading ``(major, minor, patch)`` tuple if present."""
    match = re.match(r"^[vV]?(\d+)\.(\d+)\.(\d+)", str(version or "").strip())
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _resolve_milestone_status(ms_version: str, current_version: str, default_status: str) -> str:
    """Resolve milestone status deterministically relative to ``current_version``."""
    is_open_ended = ms_version.endswith("+")
    ms_core = _parse_semver_core(ms_version)
    cur_core = _parse_semver_core(current_version)
    if ms_core is None or cur_core is None:
        return default_status
    if is_open_ended:
        return "active/current" if cur_core >= ms_core else "planned"
    if cur_core == ms_core:
        return "shipped/current"
    if cur_core > ms_core:
        return "shipped"
    return "planned"


def _escape_md_cell(text: str) -> str:
    """Flatten whitespace and escape Markdown table pipe characters."""
    cleaned = re.sub(r"[\r\n]+", " ", str(text))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned.replace("|", "\\|")


def render_living_roadmap_block(
    version: str,
    *,
    repo: str = "josh-p-dev/Fractalpus",
    repo_root: Path | None = None,
    offline_cache: Mapping[str, Any] | None = None,
) -> str:
    """Render deterministic, zero-network Markdown for the ``docs/ROADMAP.md`` autogen block.

    Makes zero subprocess calls, zero network calls, and emits no timestamps,
    usernames, hostnames, or absolute host paths.
    """
    _ = repo_root  # Accepted for caller parity; never scanned or emitted to keep CI deterministic.
    norm_version = _normalize_semver_label(version)
    ver_tag = f"v{norm_version}"
    safe_repo = _escape_md_cell(repo or "josh-p-dev/Fractalpus")

    resolved_milestones: list[dict[str, str]] = []
    for ms in LIVING_ROADMAP_MILESTONES:
        status = _resolve_milestone_status(
            ms["version"],
            norm_version,
            ms["default_status"],
        )
        resolved_milestones.append({**ms, "status": status})

    lines: list[str] = [
        "## Milestone Progress",
        "",
        f"Current release baseline: `{ver_tag}` | Repository: `{safe_repo}`",
        "",
        "| Milestone | Status | Focus | Scope |",
        "| --- | --- | --- | --- |",
    ]
    for ms in resolved_milestones:
        ms_ver = _escape_md_cell(ms["version"])
        ms_status = _escape_md_cell(ms["status"])
        ms_title = _escape_md_cell(ms["title"])
        ms_scope = _escape_md_cell(ms["scope"])
        lines.append(f"| `{ms_ver}` | `{ms_status}` | {ms_title} | {ms_scope} |")

    lines.extend(["", "## Roadmap Graph", "", "```mermaid", "flowchart LR"])
    prev_id: str | None = None
    for ms in resolved_milestones:
        node_id = ms["id"]
        label = _sanitize_mermaid_label(f"{ms['version']} ({ms['status']}): {ms['title']}")
        lines.append(f'    {node_id}["{label}"]')
        if prev_id is not None:
            lines.append(f"    {prev_id} --> {node_id}")
        prev_id = node_id
    lines.extend(["```", "", "## Active Strategic Epics & Offline Provenance", ""])

    has_explicit_cache = isinstance(offline_cache, Mapping)
    cache_issues: list[dict[str, Any]] = []
    cache_milestones: list[dict[str, Any]] = []
    if has_explicit_cache:
        assert offline_cache is not None
        raw_issues = offline_cache.get("issues")
        if isinstance(raw_issues, list):
            cache_issues = [dict(item) for item in raw_issues if isinstance(item, Mapping)]
        raw_milestones = offline_cache.get("milestones")
        if isinstance(raw_milestones, list):
            cache_milestones = [
                dict(item) for item in raw_milestones if isinstance(item, Mapping)
            ]

    if has_explicit_cache and (cache_issues or cache_milestones):
        lines.append(
            f"Provenance: explicit offline cache input (zero subprocess, zero network, "
            f"zero `gh` calls; {len(cache_milestones)} cached milestone(s), "
            f"{len(cache_issues)} cached issue(s))."
        )
        lines.append("")
        sorted_issues = sorted(
            cache_issues,
            key=lambda item: (int(item.get("number") or 0), str(item.get("title") or "")),
        )
        epic_issues = [
            item
            for item in sorted_issues
            if any(
                lbl in ("type:mega-epic", "type:epic")
                for lbl in _extract_label_names(item.get("labels"))
            )
        ]
        selected_issues = (epic_issues if epic_issues else sorted_issues)[:12]
        if selected_issues:
            for item in selected_issues:
                num = item.get("number")
                title = _escape_md_cell(str(item.get("title") or "").strip())
                if isinstance(num, int):
                    ref = _format_issue_link(item)
                    lines.append(f"- {ref} {title}" if title else f"- {ref}")
                elif title:
                    lines.append(f"- {title}")
        else:
            lines.append("- No cached strategic issues provided.")
    else:
        lines.append(
            "Provenance: deterministic canonical offline roadmap defaults "
            "(zero subprocess, zero network, zero `gh` calls)."
        )
        lines.append("")
        for ms in resolved_milestones:
            lines.append(f"- `{ms['version']}` (`{ms['status']}`): {ms['epic']}")

    lines.extend(
        [
            "",
            "### Operating Invariants",
            "",
            "- **Parallelism Default:** `#unlimited` (`null`) default across all tiers — zero arbitrary slot caps.",
            "- **Hosted API vs Local Deterministic Tiers:** Hosted `jev-1.16.0` API (`https://api.typesafe.ai`, strictly optional with deterministic offline parity) is separate from `$0` local deterministic tiers (UIA/DXGI/DOM/SmartScripts).",
            "- **Ghost Hands Hard Privacy Rail:** Private local captures only; public repo contains approved synthetic artwork/SVGs only.",
        ]
    )

    return "\n".join(lines).rstrip() + "\n"
