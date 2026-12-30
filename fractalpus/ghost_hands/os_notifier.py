"""Non-blocking cross-OS native notifications for Ghost Hands Tier-B pauses."""

from __future__ import annotations

import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any
from xml.sax.saxutils import escape as xml_escape


@dataclass(frozen=True)
class NotificationReceipt:
    """Immutable audit receipt for a Tier-B pause notification attempt."""

    backend: str
    dispatched: bool
    fallback_used: bool
    title: str
    message: str
    surface_id: str
    handoff_id: str
    timestamp_utc: str
    error: str = ""
    audio_cue_requested: bool = False
    focus_stolen: bool = False
    cursor_stolen: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize the notification receipt to a JSON-compatible dictionary."""
        return asdict(self)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _clean_text(value: str) -> str:
    return " ".join(str(value).split())


def _escape_ps_single_quoted(value: str) -> str:
    return value.replace("'", "''")


def _escape_applescript_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _build_windows_toast_script(
    title: str, message: str, *, audio_cue: bool = False
) -> str:
    xml_title = xml_escape(title)
    xml_message = xml_escape(message)
    ps_title = _escape_ps_single_quoted(xml_title)
    ps_message = _escape_ps_single_quoted(xml_message)
    audio_xml = (
        '<audio src="ms-winsoundevent:Notification.Default"/>'
        if audio_cue
        else ""
    )
    return (
        "$ErrorActionPreference = 'SilentlyContinue'; "
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
        "ContentType = WindowsRuntime] > $null; "
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, "
        "ContentType = WindowsRuntime] > $null; "
        f"$t = '{ps_title}'; "
        f"$m = '{ps_message}'; "
        "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
        '$xml.LoadXml("<toast><visual><binding template=\'ToastGeneric\'>'
        f'<text>$t</text><text>$m</text></binding></visual>{audio_xml}</toast>"); '
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
        "$notifier = [Windows.UI.Notifications.ToastNotificationManager]::"
        "CreateToastNotifier('Fractalpus.GhostHands'); "
        "$notifier.Show($toast)"
    )


def _write_stderr_fallback(stream: Any, title: str, message: str, error: str) -> None:
    line = f"[ghost-hands] {title} | {message}"
    if error:
        line = f"{line} (fallback: {error})"
    try:
        stream.write(f"{line}\n")
        flush = getattr(stream, "flush", None)
        if callable(flush):
            flush()
    except (OSError, ValueError, AttributeError, TypeError):
        return


def _resolve_platform(platform_name: str | None) -> str:
    raw = platform_name if platform_name is not None else sys.platform
    return raw.strip().lower()


def _format_notification_content(
    surface_id: str,
    handoff_id: str,
    wall_reason: str,
    step_narration: str,
) -> tuple[str, str]:
    clean_surface = _clean_text(surface_id)
    clean_handoff = _clean_text(handoff_id)
    clean_reason = _clean_text(wall_reason)
    clean_narration = _clean_text(step_narration)

    title = f"Ghost Hands Paused ({clean_surface})"
    parts = [f"Tier-B wall: {clean_reason}", f"handoff={clean_handoff}"]
    if clean_narration:
        parts.append(clean_narration)
    message = " | ".join(parts)
    return title, message


def notify_tier_b_pause(
    surface_id: str,
    handoff_id: str,
    wall_reason: str,
    *,
    step_narration: str = "",
    audio_cue: bool = False,
    platform_name: str | None = None,
    popen_fn: Any = None,
    which_fn: Any = None,
    stderr_stream: Any = None,
) -> NotificationReceipt:
    """Dispatch a non-blocking OS-native notification for a Tier-B pause.

    Supports optional non-intrusive audio cues while never stealing focus or
    cursor. Falls back to a concise single-line stderr message without raising
    if no native backend is available or spawning fails.
    """
    timestamp_utc = _utc_now_iso()
    title, message = _format_notification_content(
        surface_id, handoff_id, wall_reason, step_narration
    )
    platform_key = _resolve_platform(platform_name)
    popen = popen_fn if popen_fn is not None else subprocess.Popen
    which = which_fn if which_fn is not None else shutil.which
    stream = stderr_stream if stderr_stream is not None else sys.stderr

    backend = "stderr_fallback"
    error = ""
    command: list[str] | None = None
    popen_kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
    }

    try:
        if platform_key in {"win32", "windows"}:
            ps_bin = which("powershell") or which("pwsh")
            if not ps_bin:
                error = "missing PowerShell binary for Windows toast"
            else:
                script = _build_windows_toast_script(title, message, audio_cue=audio_cue)
                command = [
                    ps_bin,
                    "-NoProfile",
                    "-NonInteractive",
                    "-WindowStyle",
                    "Hidden",
                    "-Command",
                    script,
                ]
                popen_kwargs["creationflags"] = getattr(
                    subprocess, "CREATE_NO_WINDOW", 0
                )
                backend = "windows_toast"
        elif platform_key in {"darwin", "macos"}:
            osa_bin = which("osascript")
            if not osa_bin:
                error = "missing osascript binary for macOS notification"
            else:
                esc_title = _escape_applescript_string(title)
                esc_message = _escape_applescript_string(message)
                sound_clause = ' sound name "Glass"' if audio_cue else ""
                script = (
                    f'display notification "{esc_message}" '
                    f'with title "{esc_title}"{sound_clause}'
                )
                command = [osa_bin, "-e", script]
                backend = "macos_osascript"
        elif platform_key == "linux" or platform_key.startswith("linux"):
            notify_bin = which("notify-send")
            if not notify_bin:
                error = "missing notify-send binary for Linux notification"
            else:
                command = [notify_bin, "--app-name=Ghost Hands"]
                if audio_cue:
                    command.append("--hint=string:sound-name:message-new-instant")
                command.extend([title, message])
                backend = "linux_notify_send"
        else:
            error = f"unsupported notification platform: {platform_key or 'unknown'}"

        if command is not None:
            popen(command, **popen_kwargs)
            return NotificationReceipt(
                backend=backend,
                dispatched=True,
                fallback_used=False,
                title=title,
                message=message,
                surface_id=surface_id,
                handoff_id=handoff_id,
                timestamp_utc=timestamp_utc,
                error="",
                audio_cue_requested=audio_cue,
                focus_stolen=False,
                cursor_stolen=False,
            )
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"

    _write_stderr_fallback(stream, title, message, error)
    return NotificationReceipt(
        backend="stderr_fallback",
        dispatched=False,
        fallback_used=True,
        title=title,
        message=message,
        surface_id=surface_id,
        handoff_id=handoff_id,
        timestamp_utc=timestamp_utc,
        error=error,
        audio_cue_requested=audio_cue,
        focus_stolen=False,
        cursor_stolen=False,
    )
