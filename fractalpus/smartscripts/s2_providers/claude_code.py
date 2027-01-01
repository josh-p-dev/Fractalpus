"""Claude Code text S2 provider using read-only CLI invocation."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fractalpus._paths import load_plugin_script
from fractalpus.smartscripts.s2_providers.base import (
    Modality,
    MultimodalS2Provider,
    MultimodalS2Request,
    MultimodalS2Response,
    S2ProviderError,
    S2ProviderUnavailableError,
    enforce_pre_dispatch_guards,
    isolated_subprocess_popen_kwargs,
    kill_process_tree,
    redact_egress_text,
)
from fractalpus.smartscripts.s2_providers.registry import register_s2_provider
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_DEFAULT_MODEL_SLUG = "default"

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", re.DOTALL | re.IGNORECASE)

_CLAUDE_READ_ONLY_ARGS: tuple[str, ...] = (
    "--output-format",
    "json",
    "--no-session-persistence",
    "--permission-mode",
    "plan",
    "--disallowedTools",
    "Edit,Write,NotebookEdit",
    "--permission-prompts",
    "none",
)


def _extract_json_payload(raw_text: str) -> dict[str, Any] | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
        return {"value": parsed}
    except json.JSONDecodeError:
        pass

    match = _FENCED_JSON_RE.search(text)
    if match:
        try:
            parsed = json.loads(match.group(1))
            if isinstance(parsed, dict):
                return parsed
            return {"value": parsed}
        except json.JSONDecodeError:
            pass
    return None


def _build_prompt(request: MultimodalS2Request) -> str:
    lines: list[str] = [request.prompt.strip()]
    if request.output_schema:
        lines.append("")
        lines.append("Return ONLY valid JSON conforming to the following schema:")
        lines.append(json.dumps(request.output_schema, indent=2, sort_keys=True))
    return "\n".join(lines).strip()


def _load_portable_module() -> Any | None:
    try:
        return load_plugin_script("invoke_claude_portable")
    except (ImportError, OSError, AttributeError, RuntimeError):
        return None


def _discover_claude_bin() -> str | None:
    portable = _load_portable_module()
    if portable is not None:
        discover = getattr(portable, "discover_claude_exe", None)
        if callable(discover):
            try:
                found = discover()
                if found:
                    return str(found)
            except FileNotFoundError:
                pass
    return shutil.which("claude")


@register_s2_provider
class ClaudeCodeProvider(MultimodalS2Provider):
    """Text S2 provider backed by Claude Code CLI (read-only plan mode)."""

    provider_id = "claude_code"
    supported_modalities: frozenset[Modality] = frozenset({"text"})
    marginal_subscription = True
    priority = 25
    cost_usd = 0.0

    def __init__(
        self,
        *,
        runner_fn: Callable[..., Any] | None = None,
        model: str | None = None,
        repo_root: Path | str | None = None,
    ) -> None:
        self.runner_fn = runner_fn
        self.default_model = model or _DEFAULT_MODEL_SLUG
        self.repo_root = Path(repo_root) if repo_root is not None else None

    def is_available(self, cwd: Path | str | None = None) -> bool:
        del cwd
        if self.runner_fn is not None:
            return True
        if _load_portable_module() is not None:
            return True
        return _discover_claude_bin() is not None

    def _build_command(
        self,
        *,
        model: str,
    ) -> list[str]:
        claude_bin = _discover_claude_bin()
        if claude_bin is None:
            raise S2ProviderUnavailableError(
                f"Provider '{self.provider_id}' is unavailable (claude CLI and invoke_claude_portable not found)."
            )
        cmd: list[str] = [claude_bin, "-p"]
        if model:
            cmd.extend(["--model", model])
        cmd.extend(_CLAUDE_READ_ONLY_ARGS)
        return cmd

    def invoke(self, request: MultimodalS2Request) -> MultimodalS2Response:
        model = request.model or self.default_model
        cwd = request.repo_root or self.repo_root or Path.cwd()
        enforce_pre_dispatch_guards(
            request,
            provider_id=self.provider_id,
            model=model,
            supported_modalities=self.supported_modalities,
            cwd=cwd,
        )

        prompt = _build_prompt(request)
        attachment_sha256s = [
            att.sha256 for att in request.attachments if att.sha256
        ]
        start_t = time.monotonic()

        if self.runner_fn is not None:
            result = self.runner_fn(
                model=model,
                prompt=prompt,
                attachments=request.attachments,
                cwd=cwd,
                timeout_s=float(request.timeout_s),
            )
            if isinstance(result, str):
                raw_out = result
            elif isinstance(result, dict):
                raw_out = str(
                    result.get("raw_text")
                    or result.get("stdout")
                    or result.get("output")
                    or result.get("result")
                    or ""
                )
            else:
                raw_out = str(result)
        else:
            portable = _load_portable_module()
            portable_invoke = getattr(portable, "invoke_claude", None) if portable is not None else None
            if callable(portable_invoke):
                try:
                    portable_res = portable_invoke(
                        prompt=prompt,
                        cwd=cwd,
                        model=model,
                        timeout_s=float(request.timeout_s),
                    )
                except Exception as exc:
                    raise S2ProviderError(
                        redact_egress_text(
                            f"Provider '{self.provider_id}' execution error: {exc}"
                        )
                    ) from exc
                if isinstance(portable_res, dict):
                    raw_out = str(
                        portable_res.get("raw_text")
                        or portable_res.get("stdout")
                        or portable_res.get("output")
                        or portable_res.get("result")
                        or ""
                    )
                else:
                    raw_out = str(portable_res)
            else:
                cmd = self._build_command(model=model)
                proc: subprocess.Popen[str] | None = None
                try:
                    iso_kwargs = isolated_subprocess_popen_kwargs()
                    iso_flags = int(iso_kwargs.pop("creationflags", 0) or 0)
                    proc = subprocess.Popen(
                        cmd,
                        cwd=str(cwd),
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        shell=False,
                        **iso_kwargs,
                        **windows_silent_subprocess_kwargs(iso_flags),
                    )
                    stdout, stderr = proc.communicate(
                        input=prompt,
                        timeout=float(request.timeout_s),
                    )
                except subprocess.TimeoutExpired as exc:
                    if proc is not None:
                        kill_process_tree(proc)
                    raise S2ProviderError(
                        redact_egress_text(
                            f"Provider '{self.provider_id}' timed out after {request.timeout_s}s."
                        )
                    ) from exc
                except Exception as exc:
                    if proc is not None:
                        kill_process_tree(proc)
                    raise S2ProviderError(
                        redact_egress_text(
                            f"Provider '{self.provider_id}' execution error: {exc}"
                        )
                    ) from exc

                if proc.returncode != 0:
                    err_detail = redact_egress_text((stderr or stdout or "").strip())
                    raise S2ProviderError(
                        f"Provider '{self.provider_id}' exited with code {proc.returncode}: {err_detail}"
                    )

                raw_out = stdout or ""

        raw_text = redact_egress_text(raw_out)
        payload = _extract_json_payload(raw_text)
        latency_ms = (time.monotonic() - start_t) * 1000.0
        return MultimodalS2Response(
            payload=payload,
            raw_text=raw_text,
            provider_id=self.provider_id,
            model=model,
            latency_ms=latency_ms,
            cost_usd=self.cost_usd,
            marginal_subscription=self.marginal_subscription,
            status="ok",
            metadata={"attachment_sha256s": attachment_sha256s},
        )
