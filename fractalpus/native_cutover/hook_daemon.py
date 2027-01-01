"""Optional local loopback IPC hook daemon for sub-5ms warm hook dispatch.

Pure Python 3.10+ standard library only. Enforces:
- Strict loopback-only binding and connections (`127.0.0.1`, `::1`, `localhost`).
- Per-user random 256-bit shared token stored in an atomic `0o600` (POSIX) state file.
- Constant-time authentication (`hmac.compare_digest`) on every IPC frame.
- 4-byte big-endian uint32 length-prefixed UTF-8 JSON framing with 16 MiB cap.
- `TCP_NODELAY` on both accepted server sockets and client sockets.
- Optional native binary SHA-256 verification cached by `(mtime_ns, size)`.
- Honest reporting of `mode`, `used_native_subprocess`, and `native_bin_verified`.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import importlib.util
import ipaddress
import json
import ntpath
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any

SCHEMA_VERSION = "1.0"
PROTOCOL_VERSION = "1.0"
DEFAULT_STATE_RELPATH = Path(".ops") / "native_hook_daemon.json"
DEFAULT_HOST = "127.0.0.1"
MAX_FRAME_BYTES = 16 * 1024 * 1024
VALID_PHASES: tuple[str, ...] = (
    "pre-tool-use",
    "post-tool-use",
    "pre-invocation",
    "safety",
)
VALID_EXEC_MODES: tuple[str, ...] = (
    "auto",
    "fast_eval",
    "native_subprocess",
)
NATIVE_BINARY_CANDIDATES: tuple[str, ...] = (
    "fractalpus-nativew.exe",
    "fractalpus-native.exe",
    "fractalpus-native",
    "fractalpus-hooks.exe",
    "fractalpus-hooks",
    "hooks.exe",
)
SHA256SUMS_CANDIDATES: tuple[str, ...] = (
    "fractalpus-native-SHA256SUMS.txt",
    "SHA256SUMS.txt",
)

_LOOPBACK_V4 = ipaddress.IPv4Address("127.0.0.1")
_LOOPBACK_V6 = ipaddress.IPv6Address("::1")
_HEADER_STRUCT = struct.Struct("!I")

_WIN_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
_WIN_DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) if os.name == "nt" else 0
_WIN_CREATE_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010) if os.name == "nt" else 0
_WIN_CREATE_NEW_PROCESS_GROUP = (
    getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200) if os.name == "nt" else 0
)


def _silent_subprocess_kwargs(creationflags: int = 0) -> dict[str, Any]:
    """Return subprocess kwargs that suppress console windows on Windows."""
    try:
        from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

        return windows_silent_subprocess_kwargs(creationflags)
    except ImportError:
        pass
    if os.name == "nt":
        flags = (
            int(creationflags) & ~(_WIN_DETACHED_PROCESS | _WIN_CREATE_NEW_CONSOLE)
        ) | _WIN_CREATE_NO_WINDOW
        kwargs: dict[str, Any] = {"creationflags": flags}
        if hasattr(subprocess, "STARTUPINFO"):
            si = subprocess.STARTUPINFO()
            si.dwFlags |= int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
            si.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0))
            kwargs["startupinfo"] = si
        return kwargs
    return {"creationflags": int(creationflags)} if creationflags else {}


def _resolve_daemon_python_exe(python_exe: str | None = None) -> str:
    """Resolve a windowless Python executable for the background hook daemon."""
    target = str(python_exe) if python_exe else sys.executable
    try:
        from fractalpus import subprocess_utils
    except ImportError:
        subprocess_utils = None
    resolver = getattr(subprocess_utils, "resolve_windowless_executable", None)
    if callable(resolver):
        resolved = resolver(target)
        if resolved:
            return str(resolved)
    if os.name == "nt" and target:
        exe_path = Path(target)
        if exe_path.name.lower() != "pythonw.exe":
            pythonw = exe_path.with_name("pythonw.exe")
            if pythonw.is_file():
                return str(pythonw)
    return target

# Pure-stdlib Bucket-A deny rules (mirrors hooks/guard_universal_safety.py &
# hooks/guards/octopus_quality_reflex_guard.py so fast_eval never skips core safety).
_SECRET_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("SEC-GHP", "ghp_", re.compile(r"\bghp_[A-Za-z0-9]{20,}")),
    ("SEC-GHPAT", "github_pat_", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("SEC-SK", "sk-", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}")),
    ("SEC-AIZA", "AIza", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}")),
    ("SEC-AKIA", "AKIA", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("SEC-HF", "hf_", re.compile(r"\bhf_[A-Za-z0-9]{20,}")),
    ("SEC-XOX", "xox", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}")),
    ("SEC-PRIVKEY", "-----BEGIN ", re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")),
)
_FORBIDDEN_BASENAMES: frozenset[str] = frozenset(
    {
        ".env",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "credentials.json",
        "secrets.json",
        "application_default_credentials.json",
    }
)
_SAFE_ENV_TEMPLATES: frozenset[str] = frozenset({".env.example", ".env.sample", ".env.template"})
_CMD_BOUNDARY = r"(?:^|[;&|(){}\r\n]\s*)"
_COMMAND_DENY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "force-push",
        re.compile(
            _CMD_BOUNDARY
            + r"git(?:\.exe)?(?:\s+[^\r\n;&|]*?)?\s+push\b[^\r\n;&|]*(?:--force\b|--force-with-lease\b|\s-f\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "direct-main-push",
        re.compile(
            _CMD_BOUNDARY
            + r"git(?:\.exe)?(?:\s+[^\r\n;&|]*?)?\s+push\b(?:\s+-[^\s]+)*\s+origin\s+(?:main|master|HEAD:main|HEAD:master)(?=$|\s|[;&|(){}])",
            re.IGNORECASE,
        ),
    ),
    (
        "no-verify-bypass",
        re.compile(
            _CMD_BOUNDARY
            + r"git(?:\.exe)?(?:\s+[^\r\n;&|]*?)?\s+(?:(?:push|commit)\b[^\r\n;&|]*--no-verify\b|commit\b[^\r\n;&|]*\s-n\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "hooks-path-bypass",
        re.compile(
            _CMD_BOUNDARY + r"git(?:\.exe)?(?:\s+[^\r\n;&|]*?)?-c\s+['\"]?core\.hooksPath\s*=",
            re.IGNORECASE,
        ),
    ),
    (
        "rm-rf-worktree",
        re.compile(
            _CMD_BOUNDARY
            + r"(?:rm\s+-[rRfF]*r[rRfF]*|(?:Remove-Item|ri)\b[^\r\n;&|]*-(?:r|re|rec|recu|recur|recurs|recurse)\b|(?:rd|rmdir|del|erase)\b[^\r\n;&|]*/s\b)[^\r\n;&|]*(?:worktree|_wt\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "blanket-kill-by-name",
        re.compile(
            _CMD_BOUNDARY
            + r"(?:pkill|killall|taskkill\s+[^\r\n;&|]*/im\b|Stop-Process\s+[^\r\n;&|]*-Name\b)",
            re.IGNORECASE,
        ),
    ),
)
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+[* ]?(.+?)\s*$")
_ENV_REF_RE = re.compile(r"(?:^|[\s'\"/\\])(\.env(?:\.[A-Za-z0-9._-]+)?)(?=$|[\s'\"/\\;&|<>():])", re.IGNORECASE)


def is_loopback_host(host: str) -> bool:
    """Return True strictly for `127.0.0.1`, `::1`, or `localhost`."""
    if not isinstance(host, str):
        return False
    cleaned = host.strip()
    if not cleaned:
        return False
    if cleaned.lower() == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    return addr == _LOOPBACK_V4 or addr == _LOOPBACK_V6


def _require_loopback_host(host: str) -> str:
    if not is_loopback_host(host):
        raise ValueError(
            f"Refusing non-loopback host {host!r}; only '127.0.0.1', '::1', and 'localhost' are permitted."
        )
    cleaned = host.strip()
    if cleaned.lower() == "localhost":
        return "127.0.0.1"
    return cleaned


def _resolve_repo_root(repo_root: Path | str | None) -> Path:
    if repo_root is not None:
        return Path(repo_root).resolve()
    return Path.cwd().resolve()


def _resolve_state_path(state_path: Path | str | None, repo_root: Path | str | None) -> Path:
    if state_path is not None:
        return Path(state_path).resolve()
    return (_resolve_repo_root(repo_root) / DEFAULT_STATE_RELPATH).resolve()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        payload = json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n"
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        if os.name != "nt":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def load_daemon_state(state_path: Path) -> dict[str, Any] | None:
    """Load and minimally validate the daemon state JSON file."""
    path = Path(state_path)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    host = raw.get("host")
    port = raw.get("port")
    token = raw.get("token")
    pid = raw.get("pid")
    if (
        not isinstance(host, str)
        or not isinstance(port, int)
        or isinstance(port, bool)
        or port <= 0
        or port > 65535
        or not isinstance(token, str)
        or not token
        or not isinstance(pid, int)
        or isinstance(pid, bool)
        or pid <= 0
    ):
        return None
    return raw


def _remove_state_if_pid(state_path: Path, pid: int) -> None:
    state = load_daemon_state(state_path)
    if state is not None and state.get("pid") == pid:
        try:
            state_path.unlink(missing_ok=True)
        except OSError:
            pass


def _enable_tcp_nodelay(sock: socket.socket) -> None:
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise ConnectionError("Unexpected EOF while reading IPC frame")
        buf.extend(chunk)
    return bytes(buf)


def _recv_frame(sock: socket.socket) -> dict[str, Any]:
    header = _recv_exact(sock, _HEADER_STRUCT.size)
    (length,) = _HEADER_STRUCT.unpack(header)
    if length == 0 or length > MAX_FRAME_BYTES:
        raise ValueError(f"Invalid IPC frame length: {length}")
    body = _recv_exact(sock, length)
    parsed = json.loads(body.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise TypeError("IPC frame payload must be a JSON object")
    return parsed


def _send_frame(sock: socket.socket, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(body) > MAX_FRAME_BYTES:
        raise ValueError(f"Outgoing IPC frame exceeds max size ({len(body)} > {MAX_FRAME_BYTES})")
    sock.sendall(_HEADER_STRUCT.pack(len(body)) + body)


def _connect_loopback(host: str, port: int, *, connect_timeout_s: float, timeout_s: float) -> socket.socket:
    bind_host = _require_loopback_host(host)
    family = socket.AF_INET6 if ":" in bind_host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        _enable_tcp_nodelay(sock)
        sock.settimeout(connect_timeout_s)
        sock.connect((bind_host, port))
        sock.settimeout(timeout_s)
        return sock
    except Exception:
        sock.close()
        raise


def _ipc_request(
    state: dict[str, Any],
    request: dict[str, Any],
    *,
    connect_timeout_s: float = 0.05,
    timeout_s: float = 1.0,
) -> tuple[dict[str, Any], float]:
    host = str(state["host"])
    if not is_loopback_host(host):
        raise ValueError(f"Refusing to connect to non-loopback daemon host {host!r}")
    port = int(state["port"])
    token = str(state["token"])
    wire_req = dict(request)
    wire_req["token"] = token
    t0 = time.perf_counter()
    with _connect_loopback(host, port, connect_timeout_s=connect_timeout_s, timeout_s=timeout_s) as sock:
        _send_frame(sock, wire_req)
        resp = _recv_frame(sock)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return resp, elapsed_ms


def _find_in_dir(directory: Path) -> Path | None:
    if not directory.is_dir():
        return None
    for name in NATIVE_BINARY_CANDIDATES:
        candidate = directory / name
        if candidate.is_file():
            return candidate.resolve()
    return None


def resolve_native_binary(
    *,
    native_bin: Path | str | None = None,
    repo_root: Path | None = None,
) -> Path | None:
    """Resolve the native hooks binary following the documented precedence order."""
    if native_bin is not None:
        explicit = Path(native_bin).expanduser()
        return explicit.resolve() if explicit.is_file() else None

    env_bin = os.environ.get("FRACTALPUS_NATIVE_HOOKS_BIN", "").strip()
    if env_bin:
        candidate = Path(env_bin).expanduser()
        if candidate.is_file():
            return candidate.resolve()

    env_dir = os.environ.get("FRACTALPUS_NATIVE_BIN_DIR", "").strip()
    if env_dir:
        found = _find_in_dir(Path(env_dir).expanduser())
        if found is not None:
            return found

    config_bin_root = Path.home() / ".config" / "fractalpus" / "bin"
    if config_bin_root.is_dir():
        subdirs = sorted((p for p in config_bin_root.iterdir() if p.is_dir()), reverse=True)
        for sub in subdirs:
            found = _find_in_dir(sub)
            if found is not None:
                return found
        found = _find_in_dir(config_bin_root)
        if found is not None:
            return found

    if repo_root is not None:
        found = _find_in_dir(repo_root / ".ops" / "native_bin")
        if found is not None:
            return found

    for name in NATIVE_BINARY_CANDIDATES:
        which_path = shutil.which(name)
        if which_path:
            return Path(which_path).resolve()

    return None


def _compute_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower()


def _lookup_expected_sha256(bin_path: Path, sha256sums: Path | str | None) -> str | None:
    candidates: list[Path] = []
    if sha256sums is not None:
        candidates.append(Path(sha256sums).expanduser())
    else:
        for name in SHA256SUMS_CANDIDATES:
            candidates.append(bin_path.parent / name)
            if bin_path.parent.parent != bin_path.parent:
                candidates.append(bin_path.parent.parent / name)
    target_name = bin_path.name.lower()
    for sums_path in candidates:
        if not sums_path.is_file():
            continue
        try:
            text = sums_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            match = _SHA256_LINE_RE.match(line.strip())
            if not match:
                continue
            hex_digest, entry_path = match.groups()
            entry_name = Path(entry_path.strip()).name.lower()
            if entry_name == target_name:
                return hex_digest.lower()
    return None


class _BinaryVerifier:
    """Thread-safe SHA-256 verifier cached by `(mtime_ns, size)`."""

    def __init__(
        self,
        bin_path: Path | None,
        *,
        sha256sums: Path | str | None = None,
        expected_sha256: str | None = None,
    ) -> None:
        self._bin_path = bin_path
        self._sha256sums = sha256sums
        self._expected_sha256 = expected_sha256.strip().lower() if expected_sha256 else None
        self._lock = threading.Lock()
        self._cache_key: tuple[int, int] | None = None
        self._sha256: str | None = None
        self._verified: bool = False

    @property
    def bin_path(self) -> Path | None:
        return self._bin_path

    def status(self) -> tuple[str | None, bool]:
        if self._bin_path is None:
            return None, False
        with self._lock:
            try:
                st = self._bin_path.stat()
            except OSError:
                self._cache_key = None
                self._sha256 = None
                self._verified = False
                return None, False
            key = (st.st_mtime_ns, st.st_size)
            if key == self._cache_key and self._sha256 is not None:
                return self._sha256, self._verified
            digest = _compute_file_sha256(self._bin_path)
            expected = self._expected_sha256 or _lookup_expected_sha256(self._bin_path, self._sha256sums)
            verified = bool(expected) and hmac.compare_digest(digest, expected)
            self._cache_key = key
            self._sha256 = digest
            self._verified = verified
            return digest, verified


def _lazy_load_guard_module(repo_root: Path, relpath: str, module_name: str) -> Any | None:
    guard_path = repo_root / relpath
    if not guard_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(module_name, str(guard_path))
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except (ImportError, OSError, SyntaxError, RuntimeError, AttributeError, ValueError):
        return None
    return module


def _is_forbidden_path(path: str) -> bool:
    if not path:
        return False
    target = PureWindowsPath(ntpath.normpath(path))
    basename = target.name.lower().rstrip(" .")
    parent_name = target.parent.name.lower().rstrip(" .")
    for name in (basename, basename.partition(":")[0].rstrip(" .")):
        if name in _FORBIDDEN_BASENAMES:
            return True
        if name == "credentials" and parent_name == ".aws":
            return True
        if name.startswith(".env.") and name not in _SAFE_ENV_TEMPLATES:
            return True
        if name.endswith((".pem", ".key", ".p12", ".pfx")):
            return True
    return False


def _collect_strings(obj: Any, *, key_hint: str = "") -> tuple[list[str], list[str], list[str]]:
    """Extract candidate `(commands, paths, content_texts)` from hook payload dicts."""
    commands: list[str] = []
    paths: list[str] = []
    contents: list[str] = []

    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if isinstance(v, str):
                if kl in ("commandline", "command", "cmd", "script"):
                    commands.append(v)
                elif kl in (
                    "path",
                    "filepath",
                    "file_path",
                    "targetfile",
                    "target_file",
                    "absolutepath",
                    "target",
                ):
                    paths.append(v)
                elif kl in (
                    "content",
                    "codecontent",
                    "code_content",
                    "replacement",
                    "replacementcontent",
                    "new_string",
                    "text",
                    "diff",
                    "patch",
                ):
                    contents.append(v)
            elif isinstance(v, (dict, list)):
                sub_cmds, sub_paths, sub_contents = _collect_strings(v, key_hint=kl)
                commands.extend(sub_cmds)
                paths.extend(sub_paths)
                contents.extend(sub_contents)
    elif isinstance(obj, list):
        for item in obj:
            sub_cmds, sub_paths, sub_contents = _collect_strings(item, key_hint=key_hint)
            commands.extend(sub_cmds)
            paths.extend(sub_paths)
            contents.extend(sub_contents)
    return commands, paths, contents


def _scan_secrets(text: str) -> str | None:
    if not text:
        return None
    for rule_id, prefix, pattern in _SECRET_RULES:
        if text.find(prefix) != -1 and pattern.search(text):
            return rule_id
    return None


def _fast_eval_payload(
    phase: str,
    raw_stdin_bytes: bytes,
    *,
    optional_guards: dict[str, Any | None],
) -> tuple[dict[str, Any], float]:
    """Fail-closed pure-stdlib UTF-8/JSON validation and Bucket-A safety evaluation."""
    del optional_guards  # Hooks loaded lazily on demand; stdlib rules run inline for <1ms latency.
    t0 = time.perf_counter()
    try:
        decoded = raw_stdin_bytes.decode("utf-8")
    except UnicodeDecodeError:
        resp: dict[str, Any] = {"decision": "deny", "reason": "fail-closed: invalid UTF-8 hook payload"}
        return resp, (time.perf_counter() - t0) * 1000.0

    stripped = decoded.strip()
    if not stripped:
        return {"decision": "allow"}, (time.perf_counter() - t0) * 1000.0

    try:
        payload = json.loads(stripped)
    except ValueError:
        resp = {"decision": "deny", "reason": "fail-closed: malformed JSON hook payload"}
        return resp, (time.perf_counter() - t0) * 1000.0

    if not isinstance(payload, dict):
        resp = {"decision": "deny", "reason": "fail-closed: hook payload must be a JSON object"}
        return resp, (time.perf_counter() - t0) * 1000.0

    if phase in ("pre-tool-use", "safety"):
        commands, paths, contents = _collect_strings(payload)
        for path in paths:
            if _is_forbidden_path(path):
                resp = {
                    "decision": "deny",
                    "reason": "fail-closed: forbidden secret/credential file path",
                }
                return resp, (time.perf_counter() - t0) * 1000.0
        for cmd in commands:
            for rule_name, pattern in _COMMAND_DENY_RULES:
                if pattern.search(cmd):
                    resp = {"decision": "deny", "reason": f"fail-closed: blocked by safety rule '{rule_name}'"}
                    return resp, (time.perf_counter() - t0) * 1000.0
            for match in _ENV_REF_RE.finditer(cmd):
                if _is_forbidden_path(match.group(1)):
                    resp = {
                        "decision": "deny",
                        "reason": "fail-closed: command references forbidden .env file",
                    }
                    return resp, (time.perf_counter() - t0) * 1000.0
            sec_rule = _scan_secrets(cmd)
            if sec_rule is not None:
                resp = {"decision": "deny", "reason": f"fail-closed: secret pattern detected ({sec_rule})"}
                return resp, (time.perf_counter() - t0) * 1000.0
        for text in contents:
            sec_rule = _scan_secrets(text)
            if sec_rule is not None:
                resp = {"decision": "deny", "reason": f"fail-closed: secret pattern detected ({sec_rule})"}
                return resp, (time.perf_counter() - t0) * 1000.0

    return {"decision": "allow"}, (time.perf_counter() - t0) * 1000.0


def _decode_dispatch_stdin(req: dict[str, Any]) -> bytes:
    if "stdin_utf8" in req and isinstance(req["stdin_utf8"], str):
        return req["stdin_utf8"].encode("utf-8")
    if "stdin_b64" in req and isinstance(req["stdin_b64"], str):
        return base64.b64decode(req["stdin_b64"].encode("ascii"), validate=True)
    raise ValueError("Missing valid 'stdin_utf8' or 'stdin_b64' field")


def _run_native_subprocess(bin_path: Path, phase: str, raw_stdin_bytes: bytes) -> tuple[dict[str, Any], str, float]:
    argv = (
        [str(bin_path), "hooks", phase]
        if bin_path.name.lower().startswith("fractalpus-native")
        else [str(bin_path), phase]
    )
    t0 = time.perf_counter()
    proc = subprocess.run(
        argv,
        input=raw_stdin_bytes,
        capture_output=True,
        check=False,
        timeout=10.0,
        **_silent_subprocess_kwargs(),
    )
    native_ms = (time.perf_counter() - t0) * 1000.0
    stdout_text = proc.stdout.decode("utf-8", errors="replace")
    if proc.returncode != 0:
        err_text = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"native binary exited {proc.returncode}: {err_text or 'no stderr'}")
    try:
        parsed = json.loads(stdout_text) if stdout_text.strip() else {}
    except ValueError:
        parsed = {"raw_stdout": stdout_text}
    if not isinstance(parsed, dict):
        parsed = {"value": parsed}
    return parsed, stdout_text, native_ms


class _HookDaemonServer:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        token: str,
        state_path: Path,
        repo_root: Path,
        verifier: _BinaryVerifier,
        exec_mode: str,
    ) -> None:
        self.host = host
        self.port = port
        self._token_bytes = token.encode("utf-8")
        self._token = token
        self.state_path = state_path
        self.repo_root = repo_root
        self.verifier = verifier
        self.exec_mode = exec_mode
        self._started_monotonic = time.monotonic()
        self._started_utc = _utc_now_iso()
        self._shutdown_event = threading.Event()
        self._requests_served = 0
        self._req_lock = threading.Lock()
        self._guards_loaded = False
        self._optional_guards: dict[str, Any | None] = {}
        self._guards_lock = threading.Lock()

    def _ensure_optional_guards(self) -> dict[str, Any | None]:
        with self._guards_lock:
            if not self._guards_loaded:
                self._optional_guards = {
                    "octopus_quality_reflex_guard": _lazy_load_guard_module(
                        self.repo_root,
                        "hooks/guards/octopus_quality_reflex_guard.py",
                        "_fp_daemon_quality_reflex",
                    ),
                    "guard_universal_safety": _lazy_load_guard_module(
                        self.repo_root,
                        "hooks/guard_universal_safety.py",
                        "_fp_daemon_universal_safety",
                    ),
                }
                self._guards_loaded = True
            return self._optional_guards

    def _is_authorized(self, req: dict[str, Any]) -> bool:
        req_token = req.get("token")
        if not isinstance(req_token, str):
            return False
        return hmac.compare_digest(req_token.encode("utf-8"), self._token_bytes)

    def _handle_request(self, req: dict[str, Any]) -> dict[str, Any]:
        if not self._is_authorized(req):
            return {"ok": False, "error": "unauthorized"}

        op = req.get("op")
        if op == "ping":
            sha256, verified = self.verifier.status()
            with self._req_lock:
                served = self._requests_served
            return {
                "ok": True,
                "pid": os.getpid(),
                "port": self.port,
                "protocol_version": PROTOCOL_VERSION,
                "native_bin": str(self.verifier.bin_path) if self.verifier.bin_path else None,
                "sha256": sha256,
                "sha256_verified": verified,
                "exec_mode": self.exec_mode,
                "uptime_s": round(time.monotonic() - self._started_monotonic, 6),
                "requests_served": served,
            }

        if op == "shutdown":
            self._shutdown_event.set()
            return {"ok": True, "shutting_down": True, "pid": os.getpid()}

        if op == "dispatch":
            phase = req.get("phase")
            if not isinstance(phase, str) or phase not in VALID_PHASES:
                return {"ok": False, "error": f"invalid phase: {phase!r}"}
            try:
                raw_stdin = _decode_dispatch_stdin(req)
            except (ValueError, UnicodeError) as exc:
                return {"ok": False, "error": f"invalid stdin payload: {exc}"}

            sha256, verified = self.verifier.status()
            if self.exec_mode == "native_subprocess":
                if self.verifier.bin_path is None:
                    return {"ok": False, "error": "native binary not found for exec_mode=native_subprocess"}
                try:
                    resp_obj, stdout_text, native_ms = _run_native_subprocess(
                        self.verifier.bin_path, phase, raw_stdin
                    )
                except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
                    return {"ok": False, "error": f"native subprocess failed: {exc}"}
                with self._req_lock:
                    self._requests_served += 1
                return {
                    "ok": True,
                    "mode": "native_subprocess",
                    "used_native_subprocess": True,
                    "native_bin_verified": verified,
                    "response": resp_obj,
                    "stdout": stdout_text,
                    "native_ms": round(native_ms, 4),
                    "sha256": sha256,
                    "pid": os.getpid(),
                }

            guards = self._ensure_optional_guards()
            resp_obj, native_ms = _fast_eval_payload(phase, raw_stdin, optional_guards=guards)
            stdout_text = json.dumps(resp_obj, separators=(",", ":"))
            with self._req_lock:
                self._requests_served += 1
            return {
                "ok": True,
                "mode": "daemon_fast_eval",
                "used_native_subprocess": False,
                "native_bin_verified": verified,
                "response": resp_obj,
                "stdout": stdout_text,
                "native_ms": round(native_ms, 4),
                "sha256": sha256,
                "pid": os.getpid(),
            }

        return {"ok": False, "error": f"unknown op: {op!r}"}

    def _handle_client(self, conn: socket.socket) -> None:
        try:
            _enable_tcp_nodelay(conn)
            conn.settimeout(5.0)
            req = _recv_frame(conn)
            resp = self._handle_request(req)
            _send_frame(conn, resp)
        except (OSError, ValueError, TypeError, RuntimeError, struct.error, UnicodeError) as exc:
            try:
                _send_frame(conn, {"ok": False, "error": str(exc)})
            except OSError:
                pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def serve_forever(self) -> int:
        family = socket.AF_INET6 if ":" in self.host else socket.AF_INET
        server_sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            if os.name != "nt":
                server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server_sock.bind((self.host, self.port))
            server_sock.listen(64)
            server_sock.settimeout(0.2)
            self.port = int(server_sock.getsockname()[1])

            sha256, verified = self.verifier.status()
            state_data: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "protocol_version": PROTOCOL_VERSION,
                "pid": os.getpid(),
                "host": self.host,
                "port": self.port,
                "token": self._token,
                "native_bin": str(self.verifier.bin_path) if self.verifier.bin_path else None,
                "sha256": sha256,
                "sha256_verified": verified,
                "exec_mode": self.exec_mode,
                "started_utc": self._started_utc,
            }
            _atomic_write_json(self.state_path, state_data)

            while not self._shutdown_event.is_set():
                try:
                    conn, _addr = server_sock.accept()
                except TimeoutError:
                    continue
                except OSError:
                    if self._shutdown_event.is_set():
                        break
                    raise
                worker = threading.Thread(target=self._handle_client, args=(conn,), daemon=True)
                worker.start()
        finally:
            try:
                server_sock.close()
            except OSError:
                pass
            _remove_state_if_pid(self.state_path, os.getpid())
        return 0


def serve(
    *,
    state_path: Path | str | None = None,
    repo_root: Path | str | None = None,
    host: str = DEFAULT_HOST,
    port: int = 0,
    native_bin: Path | str | None = None,
    sha256sums: Path | str | None = None,
    expected_sha256: str | None = None,
    exec_mode: str = "auto",
) -> int:
    """Run the loopback IPC hook daemon in the foreground until shutdown."""
    bind_host = _require_loopback_host(host)
    if exec_mode not in VALID_EXEC_MODES:
        raise ValueError(f"Invalid exec_mode {exec_mode!r}; expected one of {VALID_EXEC_MODES}")
    resolved_root = _resolve_repo_root(repo_root)
    resolved_state = _resolve_state_path(state_path, resolved_root)
    resolved_bin = resolve_native_binary(native_bin=native_bin, repo_root=resolved_root)
    verifier = _BinaryVerifier(
        resolved_bin,
        sha256sums=sha256sums,
        expected_sha256=expected_sha256,
    )
    token = secrets.token_hex(32)
    server = _HookDaemonServer(
        host=bind_host,
        port=int(port),
        token=token,
        state_path=resolved_state,
        repo_root=resolved_root,
        verifier=verifier,
        exec_mode=exec_mode,
    )
    return server.serve_forever()


def status(
    *,
    state_path: Path | str | None = None,
    repo_root: Path | str | None = None,
    timeout_s: float = 1.0,
) -> dict[str, Any]:
    """Ping the running daemon and return its live status with `latency_ms`."""
    resolved_state = _resolve_state_path(state_path, repo_root)
    state = load_daemon_state(resolved_state)
    if state is None:
        return {"ok": False, "running": False, "error": "daemon state not found", "state_path": str(resolved_state)}
    try:
        resp, latency_ms = _ipc_request(state, {"op": "ping"}, connect_timeout_s=min(0.25, timeout_s), timeout_s=timeout_s)
    except (OSError, ValueError, TypeError) as exc:
        return {
            "ok": False,
            "running": False,
            "error": str(exc),
            "pid": state.get("pid"),
            "state_path": str(resolved_state),
        }
    result = dict(resp)
    result["running"] = bool(resp.get("ok"))
    result["latency_ms"] = round(latency_ms, 4)
    result["state_path"] = str(resolved_state)
    return result


def start(
    *,
    state_path: Path | str | None = None,
    repo_root: Path | str | None = None,
    host: str = DEFAULT_HOST,
    port: int = 0,
    native_bin: Path | str | None = None,
    sha256sums: Path | str | None = None,
    expected_sha256: str | None = None,
    exec_mode: str = "auto",
    startup_timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Start the detached loopback hook daemon and wait until `status()` succeeds."""
    bind_host = _require_loopback_host(host)
    if exec_mode not in VALID_EXEC_MODES:
        raise ValueError(f"Invalid exec_mode {exec_mode!r}; expected one of {VALID_EXEC_MODES}")
    resolved_root = _resolve_repo_root(repo_root)
    resolved_state = _resolve_state_path(state_path, resolved_root)

    existing = status(state_path=resolved_state, repo_root=resolved_root, timeout_s=0.25)
    if existing.get("ok"):
        existing["already_running"] = True
        return existing

    self_path = Path(__file__).resolve()
    cmd = [
        _resolve_daemon_python_exe(),
        "-B",
        *(
            [str(self_path)]
            if self_path.is_file()
            else ["-m", "fractalpus.native_cutover.hook_daemon"]
        ),
        "serve",
        "--host",
        bind_host,
        "--port",
        str(int(port)),
        "--state-path",
        str(resolved_state),
        "--repo-root",
        str(resolved_root),
        "--exec-mode",
        exec_mode,
    ]
    if native_bin is not None:
        cmd.extend(["--native-bin", str(native_bin)])
    if sha256sums is not None:
        cmd.extend(["--sha256sums", str(sha256sums)])
    if expected_sha256 is not None:
        cmd.extend(["--expected-sha256", expected_sha256])

    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "cwd": str(resolved_root),
    }
    if os.name == "nt":
        popen_kwargs.update(_silent_subprocess_kwargs(_WIN_CREATE_NEW_PROCESS_GROUP))
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    deadline = time.monotonic() + max(0.2, float(startup_timeout_s))
    last_status: dict[str, Any] = {"ok": False, "running": False, "error": "startup timed out"}
    while time.monotonic() < deadline:
        current = status(state_path=resolved_state, repo_root=resolved_root, timeout_s=0.25)
        if current.get("ok"):
            current["already_running"] = False
            return current
        last_status = current
        if proc.poll() is not None:
            raise RuntimeError(f"Hook daemon exited early with code {proc.returncode}: {last_status}")
        time.sleep(0.025)
    try:
        proc.terminate()
        proc.wait(timeout=1.0)
    except (OSError, subprocess.TimeoutExpired):
        try:
            proc.kill()
        except OSError:
            pass
    raise TimeoutError(f"Hook daemon did not become ready within {startup_timeout_s}s: {last_status}")


def stop(
    *,
    state_path: Path | str | None = None,
    repo_root: Path | str | None = None,
    timeout_s: float = 3.0,
) -> dict[str, Any]:
    """Request graceful IPC shutdown, wait for exit, and remove stale state file."""
    resolved_state = _resolve_state_path(state_path, repo_root)
    state = load_daemon_state(resolved_state)
    if state is None:
        return {"ok": True, "stopped": True, "was_running": False, "state_path": str(resolved_state)}

    pid = int(state["pid"])
    shutdown_resp: dict[str, Any] = {}
    was_running = False
    try:
        shutdown_resp, _ = _ipc_request(state, {"op": "shutdown"}, connect_timeout_s=0.2, timeout_s=min(1.0, timeout_s))
        was_running = bool(shutdown_resp.get("ok"))
    except (OSError, ValueError, TypeError):
        was_running = False

    deadline = time.monotonic() + max(0.1, float(timeout_s))
    while time.monotonic() < deadline:
        if not resolved_state.exists():
            break
        try:
            ping_resp, _ = _ipc_request(state, {"op": "ping"}, connect_timeout_s=0.05, timeout_s=0.1)
            if not ping_resp.get("ok"):
                break
        except (OSError, ValueError, TypeError):
            break
        time.sleep(0.02)

    _remove_state_if_pid(resolved_state, pid)
    return {
        "ok": True,
        "stopped": True,
        "was_running": was_running,
        "pid": pid,
        "state_path": str(resolved_state),
    }


def _load_canonical_hook_daemon(repo_root: Path | None = None) -> Any | None:
    """Lazy-load the canonical ``hooks/hook_daemon.py`` module for shared dispatch/fallback."""
    candidates: list[Path] = []
    if repo_root is not None:
        candidates.append(repo_root / "hooks" / "hook_daemon.py")
    candidates.append(Path(__file__).resolve().parents[2] / "hooks" / "hook_daemon.py")
    for candidate in candidates:
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location("_fp_canonical_hook_daemon", str(candidate))
            if spec is not None and spec.loader is not None:
                module = importlib.util.module_from_spec(spec)
                try:
                    spec.loader.exec_module(module)
                    return module
                except (ImportError, OSError, SyntaxError, RuntimeError):
                    return None
    return None


def dispatch(
    phase: str,
    raw_stdin_bytes: bytes,
    *,
    state_path: Path | str | None = None,
    repo_root: Path | str | None = None,
    timeout_s: float = 1.0,
    connect_timeout_s: float = 0.05,
    fallback_in_process: bool = False,
) -> tuple[bytes, float]:
    """Dispatch one hook event over loopback IPC and return `(stdout_utf8_bytes, latency_ms)`.

    When ``fallback_in_process=True``, unreachable/dead daemon connections fall back to
    in-process evaluation so safety blocks are never dropped.
    """
    if phase not in VALID_PHASES:
        raise ValueError(f"Invalid hook phase {phase!r}; expected one of {VALID_PHASES}")
    resolved_root = _resolve_repo_root(repo_root)
    resolved_state = _resolve_state_path(state_path, resolved_root)
    state = load_daemon_state(resolved_state)
    if state is None:
        if fallback_in_process:
            resp_obj, latency_ms = _fast_eval_payload(phase, raw_stdin_bytes, optional_guards={})
            return json.dumps(resp_obj, separators=(",", ":")).encode("utf-8"), latency_ms
        raise RuntimeError(f"Hook daemon state not found at {resolved_state}")

    try:
        req: dict[str, Any] = {
            "op": "dispatch",
            "phase": phase,
            "stdin_utf8": raw_stdin_bytes.decode("utf-8"),
        }
    except UnicodeDecodeError:
        req = {
            "op": "dispatch",
            "phase": phase,
            "stdin_b64": base64.b64encode(raw_stdin_bytes).decode("ascii"),
        }

    try:
        resp, latency_ms = _ipc_request(
            state,
            req,
            connect_timeout_s=connect_timeout_s,
            timeout_s=timeout_s,
        )
    except OSError:
        if fallback_in_process:
            canonical = _load_canonical_hook_daemon(resolved_root)
            if canonical is not None and hasattr(canonical, "_fast_eval_payload"):
                resp_obj, latency_ms = canonical._fast_eval_payload(phase, raw_stdin_bytes, optional_guards={})
            else:
                resp_obj, latency_ms = _fast_eval_payload(phase, raw_stdin_bytes, optional_guards={})
            return json.dumps(resp_obj, separators=(",", ":")).encode("utf-8"), latency_ms
        raise
    if not resp.get("ok"):
        raise RuntimeError(f"Hook daemon dispatch failed: {resp.get('error', 'unknown error')}")
    stdout_text = resp.get("stdout", "")
    if not isinstance(stdout_text, str):
        stdout_text = json.dumps(resp.get("response", {}), separators=(",", ":"))
    return stdout_text.encode("utf-8"), latency_ms


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.native_cutover.hook_daemon",
        description="Optional local loopback IPC hook daemon for Fractalpus.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--state-path", default=None, help="Override daemon state JSON path.")
        p.add_argument("--repo-root", default=None, help="Override repository root path.")

    p_start = sub.add_parser("start", help="Start detached background hook daemon.")
    _add_common(p_start)
    p_start.add_argument("--host", default=DEFAULT_HOST)
    p_start.add_argument("--port", type=int, default=0)
    p_start.add_argument("--native-bin", default=None)
    p_start.add_argument("--sha256sums", default=None)
    p_start.add_argument("--expected-sha256", default=None)
    p_start.add_argument("--exec-mode", choices=VALID_EXEC_MODES, default="auto")
    p_start.add_argument("--startup-timeout", type=float, default=5.0)

    p_serve = sub.add_parser("serve", help="Run hook daemon in the foreground.")
    _add_common(p_serve)
    p_serve.add_argument("--host", default=DEFAULT_HOST)
    p_serve.add_argument("--port", type=int, default=0)
    p_serve.add_argument("--native-bin", default=None)
    p_serve.add_argument("--sha256sums", default=None)
    p_serve.add_argument("--expected-sha256", default=None)
    p_serve.add_argument("--exec-mode", choices=VALID_EXEC_MODES, default="auto")

    p_stop = sub.add_parser("stop", help="Stop running hook daemon.")
    _add_common(p_stop)
    p_stop.add_argument("--timeout", type=float, default=3.0)

    p_status = sub.add_parser("status", help="Ping running hook daemon.")
    _add_common(p_status)
    p_status.add_argument("--timeout", type=float, default=1.0)

    p_dispatch = sub.add_parser("dispatch", help="Dispatch stdin hook payload to running daemon.")
    _add_common(p_dispatch)
    p_dispatch.add_argument("phase", choices=VALID_PHASES)
    p_dispatch.add_argument("--timeout", type=float, default=1.0)
    p_dispatch.add_argument("--connect-timeout", type=float, default=0.05)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    cmd = args.command

    if cmd == "serve":
        return serve(
            state_path=args.state_path,
            repo_root=args.repo_root,
            host=args.host,
            port=args.port,
            native_bin=args.native_bin,
            sha256sums=args.sha256sums,
            expected_sha256=args.expected_sha256,
            exec_mode=args.exec_mode,
        )

    if cmd == "start":
        res = start(
            state_path=args.state_path,
            repo_root=args.repo_root,
            host=args.host,
            port=args.port,
            native_bin=args.native_bin,
            sha256sums=args.sha256sums,
            expected_sha256=args.expected_sha256,
            exec_mode=args.exec_mode,
            startup_timeout_s=args.startup_timeout,
        )
        print(json.dumps(res, sort_keys=True))
        return 0 if res.get("ok") else 1

    if cmd == "stop":
        res = stop(
            state_path=args.state_path,
            repo_root=args.repo_root,
            timeout_s=args.timeout,
        )
        print(json.dumps(res, sort_keys=True))
        return 0 if res.get("ok") else 1

    if cmd == "status":
        res = status(
            state_path=args.state_path,
            repo_root=args.repo_root,
            timeout_s=args.timeout,
        )
        print(json.dumps(res, sort_keys=True))
        return 0 if res.get("ok") else 1

    if cmd == "dispatch":
        raw_stdin = sys.stdin.buffer.read()
        try:
            stdout_bytes, _latency_ms = dispatch(
                args.phase,
                raw_stdin,
                state_path=args.state_path,
                repo_root=args.repo_root,
                timeout_s=args.timeout,
                connect_timeout_s=args.connect_timeout,
            )
        except (OSError, ValueError, RuntimeError) as exc:
            sys.stderr.write(f"hook_daemon dispatch failed: {exc}\n")
            return 1
        sys.stdout.buffer.write(stdout_bytes)
        sys.stdout.buffer.flush()
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
