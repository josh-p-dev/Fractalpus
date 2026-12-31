"""User-configurable custom CLI System-2 multimodal provider adapter.

Reads ``multimodal_s2.custom_providers`` from ``<cwd>/.ops/fractalpus.json``
(and optional ``<cwd>/.ops/fractalpus.local.json``) and invokes configured
commands via ``subprocess.Popen(..., shell=False)`` with minimal safe env
passthrough and strict pre-dispatch guards.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.s2_providers.base import (
    Modality,
    MultimodalS2Provider,
    MultimodalS2Request,
    MultimodalS2Response,
    S2ProviderError,
    enforce_pre_dispatch_guards,
    isolated_subprocess_popen_kwargs,
    kill_process_tree,
    redact_egress_text,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_SAFE_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "COMSPEC",
    "TEMP",
    "TMP",
    "TMPDIR",
    "HOME",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
)

_CONFIG_REL_PATHS: tuple[Path, ...] = (
    Path(".ops") / "fractalpus.json",
    Path(".ops") / "fractalpus.local.json",
)


def _validate_argv_template(argv_template: Sequence[str] | Any) -> tuple[str, ...]:
    if not isinstance(argv_template, (list, tuple)) or not argv_template:
        raise ValueError("argv_template must be a non-empty list or tuple of strings")
    cleaned: list[str] = []
    for item in argv_template:
        if not isinstance(item, str) or not item:
            raise ValueError("argv_template entries must be non-empty strings")
        cleaned.append(item)
    return tuple(cleaned)


def _build_minimal_env(env_passthrough: Sequence[str]) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in _SAFE_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    for key in env_passthrough:
        if isinstance(key, str) and key and key in os.environ:
            env[key] = os.environ[key]
    return env


def _expand_argv(
    argv_template: tuple[str, ...],
    *,
    prompt: str,
    prompt_file: Path,
    output_file: Path,
    media_paths: str,
    model: str,
    schema_file: str,
) -> list[str]:
    replacements = {
        "{prompt}": prompt,
        "{prompt_file}": str(prompt_file),
        "{output_file}": str(output_file),
        "{media_paths}": media_paths,
        "{model}": model,
        "{schema_file}": schema_file,
    }
    expanded: list[str] = []
    for token in argv_template:
        out = token
        for placeholder, value in replacements.items():
            if placeholder in out:
                out = out.replace(placeholder, value)
        expanded.append(out)
    return expanded


def _parse_json_object(raw: str) -> dict[str, Any] | None:
    if not raw or not raw.strip():
        return None
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _media_paths_from_request(request: MultimodalS2Request) -> list[str]:
    paths: list[str] = []
    attachments = getattr(request, "attachments", None) or getattr(request, "media", None) or ()
    for item in attachments:
        p = getattr(item, "path", None)
        if p is not None:
            paths.append(str(p))
        elif isinstance(item, (str, Path)):
            paths.append(str(item))
    return paths


class CustomCliS2Provider(MultimodalS2Provider):
    """Generic CLI-backed multimodal S2 provider driven by an argv template."""

    def __init__(
        self,
        *,
        provider_id: str,
        argv_template: Sequence[str],
        supported_modalities: frozenset[Modality] | Sequence[Modality],
        model: str = "custom-cli",
        marginal_subscription: bool = True,
        timeout_s: float = 120.0,
        env_passthrough: Sequence[str] = (),
        priority: int = 30,
        cost_usd: float = 0.0,
    ) -> None:
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise ValueError("provider_id must be a non-empty string")
        self.provider_id = provider_id.strip()
        self.argv_template = _validate_argv_template(argv_template)
        self.supported_modalities = frozenset(supported_modalities)
        self.model = str(model or "custom-cli")
        self.marginal_subscription = bool(marginal_subscription)
        self.timeout_s = float(timeout_s)
        self.env_passthrough = tuple(
            str(k) for k in env_passthrough if isinstance(k, str) and k.strip()
        )
        self.priority = int(priority)
        self.cost_usd = float(cost_usd)

    def is_available(self, cwd: Path | str | None = None) -> bool:
        executable = self.argv_template[0]
        exe_path = Path(executable)
        if exe_path.is_file():
            return True
        if cwd is not None:
            rel_candidate = Path(cwd) / executable
            if rel_candidate.is_file():
                return True
        return shutil.which(executable) is not None

    def invoke(self, request: MultimodalS2Request) -> MultimodalS2Response:
        cwd = getattr(request, "cwd", None)
        model = getattr(request, "model", None) or self.model
        enforce_pre_dispatch_guards(
            request,
            provider_id=self.provider_id,
            model=model,
            supported_modalities=self.supported_modalities,
            cwd=cwd,
        )

        prompt_text = str(getattr(request, "prompt", "") or "")
        schema = getattr(request, "output_schema", None) or getattr(request, "schema", None)
        media_joined = os.pathsep.join(_media_paths_from_request(request))
        env = _build_minimal_env(self.env_passthrough)
        timeout_s = float(getattr(request, "timeout_s", None) or self.timeout_s)

        t0 = time.perf_counter()
        with tempfile.TemporaryDirectory(prefix="fractalpus-s2-cli-") as tmpdir:
            tmp_path = Path(tmpdir)
            prompt_file = tmp_path / "prompt.txt"
            prompt_file.write_text(prompt_text, encoding="utf-8")

            output_file = tmp_path / "output.json"

            schema_file_str = ""
            if schema is not None:
                schema_file = tmp_path / "schema.json"
                schema_text = (
                    schema
                    if isinstance(schema, str)
                    else json.dumps(schema, ensure_ascii=False, indent=2)
                )
                schema_file.write_text(schema_text, encoding="utf-8")
                schema_file_str = str(schema_file)

            argv = _expand_argv(
                self.argv_template,
                prompt=prompt_text,
                prompt_file=prompt_file,
                output_file=output_file,
                media_paths=media_joined,
                model=model,
                schema_file=schema_file_str,
            )

            proc: subprocess.Popen[str] | None = None
            try:
                iso_kwargs = isolated_subprocess_popen_kwargs()
                iso_flags = int(iso_kwargs.pop("creationflags", 0) or 0)
                proc = subprocess.Popen(
                    argv,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    shell=False,
                    env=env,
                    cwd=str(cwd) if cwd is not None else None,
                    **iso_kwargs,
                    **windows_silent_subprocess_kwargs(iso_flags),
                )
                stdout, stderr = proc.communicate(timeout=timeout_s)
            except subprocess.TimeoutExpired as exc:
                if proc is not None:
                    kill_process_tree(proc)
                msg = redact_egress_text(
                    f"custom CLI provider '{self.provider_id}' timed out after {timeout_s:.1f}s: {exc}"
                )
                raise S2ProviderError(msg) from exc
            except Exception as exc:
                if proc is not None:
                    kill_process_tree(proc)
                msg = redact_egress_text(
                    f"custom CLI provider '{self.provider_id}' failed to execute: {exc}"
                )
                raise S2ProviderError(msg) from exc

            latency_ms = (time.perf_counter() - t0) * 1000.0
            stdout_str = stdout or ""
            stderr_str = stderr or ""

            if proc.returncode != 0:
                excerpt = (stderr_str.strip() or stdout_str.strip())[:500]
                msg = redact_egress_text(
                    f"custom CLI provider '{self.provider_id}' exited with code {proc.returncode}: {excerpt}"
                )
                raise S2ProviderError(msg)

            output_source = "stdout"
            raw_text = stdout_str
            if output_file.is_file():
                try:
                    file_text = output_file.read_text(encoding="utf-8")
                except OSError:
                    file_text = ""
                if file_text.strip():
                    raw_text = file_text
                    output_source = "file"

            redacted_text = redact_egress_text(raw_text)
            payload = _parse_json_object(redacted_text)

            return MultimodalS2Response(
                status="ok",
                provider_id=self.provider_id,
                model=model,
                raw_text=redacted_text,
                payload=payload,
                latency_ms=latency_ms,
                cost_usd=self.cost_usd,
                marginal_subscription=self.marginal_subscription,
                metadata={
                    "returncode": proc.returncode,
                    "output_source": output_source,
                },
            )


def _load_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def load_custom_cli_providers(cwd: Path | str | None = None) -> list[CustomCliS2Provider]:
    """Load validated ``CustomCliS2Provider`` definitions from ``.ops/fractalpus*.json``."""
    base = Path(cwd) if cwd is not None else Path.cwd()
    providers: list[CustomCliS2Provider] = []

    for rel in _CONFIG_REL_PATHS:
        data = _load_json_dict(base / rel)
        if not data:
            continue
        section = data.get("multimodal_s2")
        if not isinstance(section, Mapping):
            continue
        raw_list = section.get("custom_providers")
        if not isinstance(raw_list, list):
            continue
        for entry in raw_list:
            if not isinstance(entry, Mapping):
                continue
            provider_id = entry.get("provider_id")
            argv_template = entry.get("argv_template")
            raw_modalities = entry.get("supported_modalities", ["text"])
            if not isinstance(raw_modalities, (list, tuple, set, frozenset)):
                raw_modalities = ["text"]
            providers.append(
                CustomCliS2Provider(
                    provider_id=str(provider_id or ""),
                    argv_template=argv_template,  # validated in __init__
                    supported_modalities=frozenset(str(m) for m in raw_modalities),
                    model=str(entry.get("model") or "custom-cli"),
                    marginal_subscription=bool(entry.get("marginal_subscription", True)),
                    timeout_s=float(entry.get("timeout_s", 120.0)),
                    env_passthrough=tuple(entry.get("env_passthrough") or ()),
                    priority=int(entry.get("priority", 30)),
                    cost_usd=float(entry.get("cost_usd", 0.0)),
                )
            )

    return providers
