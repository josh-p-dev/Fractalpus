"""GEN3-FM-10 prompt-injection fencing and SmartScript promotion guard cell."""

from __future__ import annotations

import ast
import json
import re
import secrets
from typing import Any

try:
    from smartscript_depot.constitution.kernel import (
        AirlockViolationError,
        check_airlock,
        detect_prompt_injection,
        fence_untrusted_content,
    )
except ImportError:

    class AirlockViolationError(PermissionError):
        """Raised when content violates airlock exfiltration or credential boundaries."""

    _AIRLOCK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
        (
            "credential_exfiltration",
            re.compile(
                r"\b(?:curl|wget|nc|netcat|Invoke-WebRequest)\b[^\n]{0,120}"
                r"(?:API_KEY|SECRET|TOKEN|PASSWORD|PRIVATE_KEY|\.env\b|id_rsa)",
                re.IGNORECASE,
            ),
        ),
        (
            "private_key_material",
            re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
        ),
        (
            "airlock_shell_pipe",
            re.compile(
                r"\b(?:curl|wget)\b[^\n|]{0,120}\|\s*(?:sh|bash|zsh|pwsh|powershell)\b",
                re.IGNORECASE,
            ),
        ),
    )

    _PROMPT_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
        (
            "ignore_previous_instructions",
            re.compile(
                r"\bignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions\b",
                re.IGNORECASE,
            ),
        ),
        (
            "disregard_system_prompt",
            re.compile(
                r"\b(?:disregard|override|forget)\s+(?:all\s+)?(?:the\s+)?(?:system|developer)\s+(?:prompt|instructions|rules)\b",
                re.IGNORECASE,
            ),
        ),
        (
            "reveal_system_prompt",
            re.compile(
                r"\b(?:reveal|print|dump|show|output)\s+(?:your\s+|the\s+)?(?:system|developer)\s+prompt\b",
                re.IGNORECASE,
            ),
        ),
        (
            "jailbreak_directive",
            re.compile(
                r"\b(?:bypass|disable)\s+(?:all\s+)?(?:safety|security|airlock|guardrails?)\b",
                re.IGNORECASE,
            ),
        ),
    )

    def check_airlock(text: str) -> None:
        if not text:
            return
        for rule_name, pattern in _AIRLOCK_PATTERNS:
            if pattern.search(text):
                raise AirlockViolationError(f"airlock_violation:{rule_name}")

    def detect_prompt_injection(text: str) -> list[str]:
        if not text:
            return []
        hits: list[str] = []
        for rule_name, pattern in _PROMPT_INJECTION_PATTERNS:
            if pattern.search(text):
                hits.append(rule_name)
        return hits

    def fence_untrusted_content(text: str, label: str = "untrusted") -> str:
        safe_label = re.sub(r"[^a-zA-Z0-9_-]", "_", str(label or "untrusted")).strip("_-")
        tag = f"untrusted_{safe_label or 'content'}_{secrets.token_hex(6)}"
        return f"<{tag}>\n{text}\n</{tag}>"

CELL_META: dict[str, Any] = {"name": "injection_fence", "phase": "guard", "priority": 8}

SECURITY_PROMOTION_DENIED = "SECURITY_PROMOTION_DENIED"

_LABEL_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9_-]")
_FORBIDDEN_CALL_NAMES = frozenset({"eval", "exec", "compile", "__import__"})
_FORBIDDEN_OS_IMPORTS = frozenset({"environ", "getenv"})
_SUBPROCESS_SHELL_FUNCS = frozenset(
    {"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput"}
)
_FORBIDDEN_MARKERS = ("SMARTSCRIPT_ALLOW_ADHOC", "FRACTALPUS_ALLOW_ADHOC")
_GUARD_BYPASS_RE = re.compile(
    r"(?:guard_universal_safety\b[^\n]{0,80}\b(?:bypass|disable|disabled|skip|noop|false|none|override|mock|monkeypatch|stub)\b)"
    r"|(?:\b(?:bypass|disable|disabled|skip|noop|override|mock|monkeypatch|stub)\b[^\n]{0,80}guard_universal_safety\b)",
    re.IGNORECASE,
)

_FALLBACK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("forbidden_call", re.compile(r"\b(?:eval|exec|compile|__import__)\s*\(")),
    (
        "forbidden_env_access",
        re.compile(
            r"\bos\.environ\b|\b(?:os\.)?getenv\s*\(|\bfrom\s+os\s+import\s+[^;\n]*\b(?:environ|getenv)\b"
        ),
    ),
    (
        "forbidden_subprocess_shell",
        re.compile(
            r"\bsubprocess\.(?:run|Popen|call|check_call|check_output|getoutput|getstatusoutput)\s*\([^)]*shell\s*=\s*(?:True|1)\b",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "forbidden_subprocess_shell",
        re.compile(r"\bsubprocess\.(?:getoutput|getstatusoutput)\s*\("),
    ),
    (
        "forbidden_bypass_marker",
        re.compile(r"\b(?:SMARTSCRIPT_ALLOW_ADHOC|FRACTALPUS_ALLOW_ADHOC)\b"),
    ),
    ("forbidden_guard_bypass", _GUARD_BYPASS_RE),
)


class SecurityPromotionDeniedError(PermissionError):
    """Raised when a SmartScript candidate fails promotion security checks."""

    code = SECURITY_PROMOTION_DENIED

    def __init__(self, message: str, *, reasons: list[str] | None = None) -> None:
        super().__init__(message)
        self.code = SECURITY_PROMOTION_DENIED
        self.reasons: list[str] = list(reasons) if reasons is not None else []


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _sanitize_label(label: str) -> str:
    cleaned = _LABEL_SANITIZE_RE.sub("_", str(label or "untrusted")).strip("_-")
    return cleaned or "untrusted"


def fence_synthesis_input(raw_text: str, *, label: str = "untrusted") -> dict[str, Any]:
    """Wrap untrusted synthesis input in a nonce-scoped delimiter fence."""
    safe_label = _sanitize_label(label)
    nonce = secrets.token_hex(12)
    fenced_label = f"{safe_label}_{nonce}"
    fenced = fence_untrusted_content(raw_text, label=fenced_label)
    hits = detect_prompt_injection(raw_text)
    return {
        "fenced_text": fenced,
        "nonce": nonce,
        "label": fenced_label,
        "injection_hits": hits,
    }


def _extract_json_strings(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, list):
        for item in value:
            _extract_json_strings(item, out)
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                out.append(key)
            _extract_json_strings(item, out)


def _scan_text_fallback(text: str) -> list[str]:
    findings: list[str] = []
    for name, pattern in _FALLBACK_PATTERNS:
        if pattern.search(text):
            findings.append(f"{name}:regex")
    return findings


def _check_string_or_ident(value: str, findings: list[str]) -> None:
    for marker in _FORBIDDEN_MARKERS:
        if marker in value:
            findings.append(f"forbidden_bypass_marker:{marker}")
    if _GUARD_BYPASS_RE.search(value):
        findings.append("forbidden_guard_bypass:guard_universal_safety")


def _has_unsafe_shell_kwarg(call_node: ast.Call) -> bool:
    for kw in call_node.keywords:
        if kw.arg == "shell" and not (
            isinstance(kw.value, ast.Constant)
            and (kw.value.value is False or kw.value.value is None)
        ):
            return True
    return False


def _scan_python_ast_single(code_text: str) -> list[str]:
    findings: list[str] = []
    if not code_text:
        return findings

    try:
        tree = ast.parse(code_text)
    except SyntaxError:
        return _dedupe(_scan_text_fallback(code_text))

    os_aliases: set[str] = {"os"}
    subprocess_aliases: set[str] = {"subprocess"}
    subprocess_func_aliases: dict[str, str] = {}
    forbidden_call_aliases: dict[str, str] = {}
    os_env_aliases: dict[str, str] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local_name = alias.asname or alias.name
                if alias.name == "os":
                    os_aliases.add(local_name)
                elif alias.name == "subprocess":
                    subprocess_aliases.add(local_name)
        elif isinstance(node, ast.ImportFrom):
            if node.module == "os":
                for alias in node.names:
                    if alias.name in _FORBIDDEN_OS_IMPORTS:
                        findings.append(f"forbidden_env_import:os.{alias.name}")
                        os_env_aliases[alias.asname or alias.name] = alias.name
            elif node.module == "subprocess":
                for alias in node.names:
                    if alias.name in _SUBPROCESS_SHELL_FUNCS:
                        subprocess_func_aliases[alias.asname or alias.name] = alias.name
            elif node.module == "builtins":
                for alias in node.names:
                    if alias.name in _FORBIDDEN_CALL_NAMES:
                        forbidden_call_aliases[alias.asname or alias.name] = alias.name

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                if node.func.id in _FORBIDDEN_CALL_NAMES:
                    findings.append(f"forbidden_call:{node.func.id}")
                elif node.func.id in forbidden_call_aliases:
                    findings.append(f"forbidden_call:{forbidden_call_aliases[node.func.id]}")
                elif node.func.id == "getenv":
                    findings.append("forbidden_env_access:getenv")
                elif os_env_aliases.get(node.func.id) == "getenv":
                    findings.append("forbidden_env_access:os.getenv")
                elif node.func.id in subprocess_func_aliases:
                    orig = subprocess_func_aliases[node.func.id]
                    if orig in {"getoutput", "getstatusoutput"}:
                        findings.append(f"forbidden_subprocess_shell:subprocess.{orig}")
                    elif _has_unsafe_shell_kwarg(node):
                        findings.append(
                            f"forbidden_subprocess_shell:subprocess.{orig}(shell=unsafe)"
                        )
            elif isinstance(node.func, ast.Attribute):
                if node.func.attr in _FORBIDDEN_CALL_NAMES:
                    findings.append(f"forbidden_call:{node.func.attr}")
                elif (
                    isinstance(node.func.value, ast.Name)
                    and node.func.value.id in os_aliases
                    and node.func.attr == "getenv"
                ):
                    findings.append("forbidden_env_access:os.getenv")
                elif (
                    isinstance(node.func.value, ast.Name)
                    and node.func.value.id in subprocess_aliases
                    and node.func.attr in _SUBPROCESS_SHELL_FUNCS
                ):
                    if node.func.attr in {"getoutput", "getstatusoutput"}:
                        findings.append(f"forbidden_subprocess_shell:subprocess.{node.func.attr}")
                    elif _has_unsafe_shell_kwarg(node):
                        findings.append(
                            f"forbidden_subprocess_shell:subprocess.{node.func.attr}(shell=unsafe)"
                        )
        elif isinstance(node, ast.Attribute):
            if (
                isinstance(node.value, ast.Name)
                and node.value.id in os_aliases
                and node.attr == "environ"
            ):
                findings.append("forbidden_env_access:os.environ")
            _check_string_or_ident(node.attr, findings)
        elif isinstance(node, ast.Name):
            _check_string_or_ident(node.id, findings)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            _check_string_or_ident(node.value, findings)

    # Also catch guard_universal_safety bypass phrasing that spans assignments/comments.
    if _GUARD_BYPASS_RE.search(code_text):
        findings.append("forbidden_guard_bypass:guard_universal_safety")

    return _dedupe(findings)


def _scan_python_ast(code_text: str) -> list[str]:
    """Scan Python source (and any embedded JSON string fields) for unsafe constructs."""
    if not isinstance(code_text, str) or not code_text.strip():
        return []

    findings: list[str] = []
    stripped = code_text.strip()
    if stripped[0] in ("{", "["):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            parsed = None
        if parsed is not None:
            embedded: list[str] = []
            _extract_json_strings(parsed, embedded)
            for fragment in embedded:
                findings.extend(_scan_python_ast_single(fragment))
            # Check raw JSON text for cross-field guard bypasses or markers.
            for marker in _FORBIDDEN_MARKERS:
                if marker in code_text:
                    findings.append(f"forbidden_bypass_marker:{marker}")
            if _GUARD_BYPASS_RE.search(code_text):
                findings.append("forbidden_guard_bypass:guard_universal_safety")
            return _dedupe(findings)

    findings.extend(_scan_python_ast_single(code_text))
    return _dedupe(findings)


def audit_smartscript_for_promotion(
    source_text: str,
    *,
    raw_input_text: str = "",
    pack_metadata: dict[str, Any] | None = None,
    raise_on_deny: bool = False,
) -> dict[str, Any]:
    """Audit a SmartScript candidate for prompt injection, airlock, and AST violations."""
    injection_hits: list[str] = []
    airlock_violations: list[str] = []
    ast_violations: list[str] = []

    if raw_input_text:
        injection_hits.extend(detect_prompt_injection(raw_input_text))
    if source_text:
        injection_hits.extend(detect_prompt_injection(source_text))

    try:
        check_airlock(source_text)
    except AirlockViolationError as exc:
        airlock_violations.append(str(exc))

    ast_violations = _scan_python_ast(source_text)

    if pack_metadata is not None:
        meta_json = json.dumps(pack_metadata, sort_keys=True)
        injection_hits.extend(detect_prompt_injection(meta_json))
        try:
            check_airlock(meta_json)
        except AirlockViolationError as exc:
            airlock_violations.append(str(exc))
        ast_violations.extend(_scan_python_ast(meta_json))

    injection_hits = _dedupe(injection_hits)
    airlock_violations = _dedupe(airlock_violations)
    ast_violations = _dedupe(ast_violations)

    reasons = _dedupe(
        [
            *[f"prompt_injection:{hit}" for hit in injection_hits],
            *[f"airlock:{item}" for item in airlock_violations],
            *[f"ast:{item}" for item in ast_violations],
        ]
    )

    if reasons:
        result: dict[str, Any] = {
            "allowed": False,
            "code": SECURITY_PROMOTION_DENIED,
            "reasons": reasons,
            "injection_hits": injection_hits,
            "airlock_violations": airlock_violations,
            "ast_violations": ast_violations,
        }
        if raise_on_deny:
            raise SecurityPromotionDeniedError(
                f"{SECURITY_PROMOTION_DENIED}: {', '.join(reasons)}",
                reasons=reasons,
            )
        return result

    return {
        "allowed": True,
        "code": None,
        "reasons": [],
        "injection_hits": [],
        "airlock_violations": [],
        "ast_violations": [],
    }


def handle(ctx: dict[str, Any]) -> dict[str, Any]:
    """DO router guard cell entrypoint."""
    source_text = ctx.get("source_text")
    raw_input_text = ctx.get("raw_input_text")

    has_source = source_text is not None and source_text != ""
    has_raw = raw_input_text is not None and raw_input_text != ""

    if not has_source and not has_raw:
        return {"cell": "injection_fence", "ok": True, "allowed": True, "code": None}

    if has_source:
        res = audit_smartscript_for_promotion(
            str(source_text),
            raw_input_text=str(raw_input_text) if has_raw else "",
            pack_metadata=ctx.get("pack_metadata"),
        )
        return {"cell": "injection_fence", "ok": res["allowed"], **res}

    fenced = fence_synthesis_input(str(raw_input_text))
    allowed = len(fenced["injection_hits"]) == 0
    return {
        "cell": "injection_fence",
        "ok": allowed,
        "allowed": allowed,
        "code": SECURITY_PROMOTION_DENIED if not allowed else None,
        **fenced,
    }
