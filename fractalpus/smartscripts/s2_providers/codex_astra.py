"""Codex / Astra multimodal S2 provider using read-only CLI invocation."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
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

try:
    _DEFAULT_MODEL_SLUG = str(load_plugin_script("config_loader").MODEL_SLUG_GPT_6_3_ASTRA)
except (ImportError, AttributeError):
    _DEFAULT_MODEL_SLUG = "gpt-6.3-astra"

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", re.DOTALL | re.IGNORECASE)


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


def _portable_script_path(cwd: Path) -> Path:
    return cwd / "scripts" / "invoke_astra_portable.py"


def _wrap_windows_cmd_shim(argv: list[str], *, platform: str | None = None) -> list[str]:
    if not argv:
        return argv
    plat = sys.platform if platform is None else platform
    if plat == "win32" and argv[0].lower().endswith((".cmd", ".bat")):
        comspec = os.environ.get("COMSPEC", "cmd.exe")
        return [comspec, "/d", "/s", "/c", *argv]
    return argv


@register_s2_provider
class CodexAstraProvider(MultimodalS2Provider):
    """Multimodal S2 provider backed by Codex CLI / Astra (text, image, video)."""

    provider_id = "codex_astra"
    supported_modalities: frozenset[Modality] = frozenset(
        {"text", "image", "video"}
    )
    marginal_subscription = True
    priority = 20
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
        if self.runner_fn is not None:
            return True
        if shutil.which("codex") is not None:
            return True
        root = Path(cwd) if cwd is not None else (self.repo_root or Path.cwd())
        return _portable_script_path(root).is_file()

    def _build_command(
        self,
        *,
        model: str,
        prompt: str = "",
        request: MultimodalS2Request,
        out_path: Path,
        cwd: Path,
    ) -> list[str]:
        del prompt  # Prompts are always transported via UTF-8 stdin, never argv.
        codex_bin = shutil.which("codex")
        if codex_bin is not None:
            cmd: list[str] = [codex_bin, "exec", "-m", model, "-s", "read-only"]
            for att in request.attachments:
                cmd.extend(["-i", str(att.path)])
            cmd.extend(["-o", str(out_path), "-"])
            return _wrap_windows_cmd_shim(cmd)

        portable = _portable_script_path(cwd)
        if portable.is_file():
            cmd = [sys.executable, str(portable), "-m", model, "-s", "read-only"]
            for att in request.attachments:
                cmd.extend(["-i", str(att.path)])
            cmd.extend(["-o", str(out_path), "--prompt-stdin"])
            return cmd

        raise S2ProviderUnavailableError(
            f"Provider '{self.provider_id}' is unavailable (codex CLI and invoke_astra_portable.py not found)."
        )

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

        fd, tmp_name = tempfile.mkstemp(prefix="codex_astra_s2_", suffix=".txt")
        os.close(fd)
        out_path = Path(tmp_name)

        try:
            if self.runner_fn is not None:
                result = self.runner_fn(
                    model=model,
                    prompt=prompt,
                    attachments=request.attachments,
                    out_path=out_path,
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
                        or ""
                    )
                else:
                    raw_out = (
                        out_path.read_text(encoding="utf-8", errors="replace")
                        if out_path.exists()
                        else str(result)
                    )
            else:
                cmd = self._build_command(
                    model=model,
                    prompt=prompt,
                    request=request,
                    out_path=out_path,
                    cwd=cwd,
                )
                proc: subprocess.Popen[str] | None = None
                has_stdin_payload = bool(prompt and prompt.strip())
                try:
                    iso_kwargs = isolated_subprocess_popen_kwargs()
                    iso_flags = int(iso_kwargs.pop("creationflags", 0) or 0)
                    proc = subprocess.Popen(
                        cmd,
                        cwd=str(cwd),
                        stdin=subprocess.PIPE if has_stdin_payload else subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        shell=False,
                        **iso_kwargs,
                        **windows_silent_subprocess_kwargs(iso_flags),
                    )
                    if has_stdin_payload:
                        stdout, stderr = proc.communicate(
                            input=prompt,
                            timeout=float(request.timeout_s),
                        )
                    else:
                        stdout, stderr = proc.communicate(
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

                if out_path.exists() and out_path.stat().st_size > 0:
                    raw_out = out_path.read_text(encoding="utf-8", errors="replace")
                else:
                    raw_out = stdout or ""

            raw_text = redact_egress_text(raw_out)
            payload = _extract_json_payload(raw_text)
        finally:
            if out_path.exists():
                try:
                    out_path.unlink()
                except OSError:
                    pass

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
