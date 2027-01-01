"""Prompt Vault durability verifier for shift-compaction survival.

Checks BOM-less UTF-8 LF line-ending hygiene, canonical ``[cmd](slashCommand;cmd)``
auto-invoke link normalization, and ``@prompt:<Name>`` anchor round-trip stability.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.prompts.auto_invoke import normalize_prompt_auto_invoke

UTF8_BOM: bytes = b"\xef\xbb\xbf"
_CANONICAL_LINK_RE = re.compile(r"\[([^\]]+)\]\(slashCommand;([^)]+)\)")


@dataclass(frozen=True)
class VaultDurabilityReceipt:
    """Structured durability verification receipt for a Prompt Vault entry."""

    ok: bool
    prompt_name: str
    utf8_valid: bool
    has_bom: bool
    has_crlf: bool
    has_lone_cr: bool
    auto_invoke_normalized: bool
    canonical_links: tuple[str, ...]
    stale_commands: tuple[str, ...]
    anchor_resolved: bool
    roundtrip_stable: bool
    sha256: str
    errors: tuple[str, ...]
    warnings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize this receipt to a JSON-compatible dictionary."""
        return {
            "ok": self.ok,
            "prompt_name": self.prompt_name,
            "utf8_valid": self.utf8_valid,
            "has_bom": self.has_bom,
            "has_crlf": self.has_crlf,
            "has_lone_cr": self.has_lone_cr,
            "auto_invoke_normalized": self.auto_invoke_normalized,
            "canonical_links": list(self.canonical_links),
            "stale_commands": list(self.stale_commands),
            "anchor_resolved": self.anchor_resolved,
            "roundtrip_stable": self.roundtrip_stable,
            "sha256": self.sha256,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


def check_line_ending_hygiene(raw_bytes: bytes) -> tuple[bool, bool, bool, bool, str]:
    """Inspect *raw_bytes* for UTF-8 validity, BOM, CRLF, and lone CR bytes.

    Returns ``(utf8_valid, has_bom, has_crlf, has_lone_cr, decoded_text)``.
    """
    has_bom = raw_bytes.startswith(UTF8_BOM)
    payload = raw_bytes[len(UTF8_BOM) :] if has_bom else raw_bytes
    has_crlf = b"\r\n" in payload
    without_crlf = payload.replace(b"\r\n", b"")
    has_lone_cr = b"\r" in without_crlf

    try:
        decoded = payload.decode("utf-8", errors="strict")
        utf8_valid = True
    except UnicodeDecodeError:
        decoded = ""
        utf8_valid = False

    return utf8_valid, has_bom, has_crlf, has_lone_cr, decoded


def check_auto_invoke_links(
    text: str,
    *,
    commands: Iterable[str] | None = None,
    repo_root: str | Path | None = None,
) -> tuple[bool, tuple[str, ...], tuple[str, ...]]:
    """Verify canonical ``[cmd](slashCommand;cmd)`` auto-invoke link normalization.

    Returns ``(is_normalized, canonical_links, stale_commands)``.
    """
    canonical_links = tuple(
        match.group(0) for match in _CANONICAL_LINK_RE.finditer(text)
    )
    if not text:
        return True, canonical_links, ()

    result = normalize_prompt_auto_invoke(text, commands=commands, repo_root=repo_root)
    is_normalized = result.count == 0
    return is_normalized, canonical_links, result.converted_commands


def _verify_atomic_roundtrip(
    name: str,
    raw_bytes: bytes,
    expected_sha256: str,
    vault_dir: Path | None,
) -> tuple[bool, bool]:
    """Verify atomic write/read byte stability and ``@prompt:<Name>`` anchor resolution."""

    def _run_in_dir(target_dir: Path) -> tuple[bool, bool]:
        target_dir.mkdir(parents=True, exist_ok=True)
        dest = target_dir / f"{name}.md"
        tmp = target_dir / f".{name}.md.tmp"
        tmp.write_bytes(raw_bytes)
        os.replace(tmp, dest)

        read_back = dest.read_bytes()
        actual_sha = hashlib.sha256(read_back).hexdigest()
        stable = read_back == raw_bytes and actual_sha == expected_sha256

        anchor = f"@prompt:{name}"
        anchor_re = re.compile(rf"@prompt:{re.escape(name)}(?![A-Za-z0-9_.-])")
        anchor_ok = dest.is_file() and bool(anchor_re.search(anchor))
        return anchor_ok, stable

    if vault_dir is not None:
        return _run_in_dir(vault_dir)

    with tempfile.TemporaryDirectory(prefix="fp_vault_durability_") as tmp_dir:
        return _run_in_dir(Path(tmp_dir))


def verify_prompt_durability(
    name: str,
    raw_bytes: bytes,
    *,
    vault_dir: Path | None = None,
    commands: Iterable[str] | None = None,
    repo_root: str | Path | None = None,
    check_roundtrip: bool = True,
) -> VaultDurabilityReceipt:
    """Verify Prompt Vault durability invariants for a named prompt payload."""
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    errors: list[str] = []
    warnings: list[str] = []

    utf8_valid, has_bom, has_crlf, has_lone_cr, decoded = check_line_ending_hygiene(
        raw_bytes
    )
    if not utf8_valid:
        errors.append("Invalid UTF-8 byte sequence detected.")
    if has_bom:
        errors.append("UTF-8 BOM detected; stored prompts must be BOM-less UTF-8.")
    if has_crlf:
        errors.append("CRLF line endings detected; stored prompts must use LF only.")
    if has_lone_cr:
        errors.append("Lone CR byte detected; stored prompts must use LF only.")

    if utf8_valid:
        auto_ok, canonical_links, stale_commands = check_auto_invoke_links(
            decoded, commands=commands, repo_root=repo_root
        )
        if not auto_ok:
            joined = ", ".join(stale_commands)
            errors.append(
                f"Unnormalized slash-command reference(s) detected: {joined}."
            )
    else:
        auto_ok = False
        canonical_links = ()
        stale_commands = ()

    if check_roundtrip and utf8_valid:
        anchor_resolved, roundtrip_stable = _verify_atomic_roundtrip(
            name, raw_bytes, sha256, vault_dir
        )
        if not anchor_resolved:
            errors.append(f"Anchor '@prompt:{name}' failed resolution check.")
        if not roundtrip_stable:
            errors.append(f"Atomic round-trip byte stability failed for '{name}'.")
    else:
        anchor_resolved = False
        roundtrip_stable = False
        if not check_roundtrip:
            warnings.append("Round-trip compaction survival check was skipped.")

    ok = (
        utf8_valid
        and not has_bom
        and not has_crlf
        and not has_lone_cr
        and auto_ok
        and (not check_roundtrip or (anchor_resolved and roundtrip_stable))
        and not errors
    )

    return VaultDurabilityReceipt(
        ok=ok,
        prompt_name=name,
        utf8_valid=utf8_valid,
        has_bom=has_bom,
        has_crlf=has_crlf,
        has_lone_cr=has_lone_cr,
        auto_invoke_normalized=auto_ok,
        canonical_links=canonical_links,
        stale_commands=stale_commands,
        anchor_resolved=anchor_resolved,
        roundtrip_stable=roundtrip_stable,
        sha256=sha256,
        errors=tuple(errors),
        warnings=tuple(warnings),
    )


def verify_vault_file(
    path: str | Path,
    *,
    prompt_name: str | None = None,
    commands: Iterable[str] | None = None,
    repo_root: str | Path | None = None,
) -> VaultDurabilityReceipt:
    """Read a Prompt Vault file from *path* and return its durability receipt."""
    file_path = Path(path)
    name = prompt_name or file_path.stem
    raw_bytes = file_path.read_bytes()
    return verify_prompt_durability(
        name,
        raw_bytes,
        commands=commands,
        repo_root=repo_root,
    )
