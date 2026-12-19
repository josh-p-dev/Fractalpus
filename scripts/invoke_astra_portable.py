"""Portable cross-harness dispatcher for scoped GPT-6.3 Astra missions via local Codex CLI.

Project-agnostic (zero hardcoded repository paths or domain strings):
  1. Auto-discovers `codex` (`--codex-exe` -> `CODEX_CLI_PATH` -> `PATH` -> newest
     `%LOCALAPPDATA%\\OpenAI\\Codex\\bin\\*\\codex.exe`).
  2. Never reads `sys.stdin` implicitly unless `--prompt-stdin` or `--prompt -` is passed
     (prevents non-interactive shell hangs).
  3. Preserves rollout persistence by default (`--ephemeral` OFF) so Astra's internal
     subagents can fork cleanly without `no rollout found` errors.
  4. Enforces approved model policy (`gpt-6.3-astra`), mutually exclusive `review`
     selectors, and project-declared `forbidden_path_patterns` from `<repo>/.ops/ORG_CONFIG.json`.
  5. Writes `-o` to a sibling temp file and publishes atomically to `--output` ONLY
     after `exit_code == 0` so failed/timed-out runs never overwrite clean reports.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Sequence

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import config_loader  # noqa: E402

try:
    import pcp_engine  # noqa: E402
except Exception:  # pragma: no cover
    pcp_engine = None  # type: ignore[assignment]

DEFAULT_MODEL = config_loader.resolve_model("peer_sniper")
DEFAULT_EFFORT = str((config_loader.load_config().get("models") or {}).get("peer_sniper_effort") or "high")
APPROVED_MODELS = config_loader.resolve_allowed_peer_sniper_models()
VALID_EFFORTS = ("low", "medium", "high", "xhigh", "max")
VALID_MODES = ("audit", "review", "challenger")
_SESSION_ID_RE = re.compile(r"^session id:\s*([0-9a-fA-F-]+)\s*$", re.MULTILINE)


@dataclass(frozen=True)
class PortableAstraReceipt:
    mode: str
    model: str
    effort: str
    codex_exe: str
    cwd: str
    exit_code: int
    elapsed_s: float
    session_id: str | None
    output_path: str | None
    output_bytes: int
    output_sha256: str | None
    log_path: str | None
    argv: list[str]


def load_forbidden_patterns(cwd: Path) -> list[re.Pattern[str]]:
    return config_loader.resolve_forbidden_patterns(cwd)


def validate_forbidden(text: str, paths: Sequence[Path], patterns: Sequence[re.Pattern[str]]) -> None:
    for pat in patterns:
        if text and pat.search(text):
            raise ValueError(f"Refusing Astra dispatch: prompt matches forbidden pattern `{pat.pattern}`.")
        for p in paths:
            if pat.search(str(p)):
                raise ValueError(f"Refusing Astra dispatch: path `{p}` matches forbidden pattern `{pat.pattern}`.")


def discover_codex_exe(explicit: str | None = None) -> Path:
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return p
        raise FileNotFoundError(f"Explicit --codex-exe not found: {explicit}")
    env_p = os.environ.get("CODEX_CLI_PATH", "").strip()
    if env_p and Path(env_p).is_file():
        return Path(env_p)
    if which_p := shutil.which("codex"):
        return Path(which_p)
    lad = os.environ.get("LOCALAPPDATA", "").strip()
    if lad:
        bin_root = Path(lad) / "OpenAI" / "Codex" / "bin"
        if bin_root.is_dir():
            cands = sorted(bin_root.rglob("codex.exe"), key=lambda x: x.stat().st_mtime, reverse=True)
            if cands:
                return cands[0]
    raise FileNotFoundError("Could not locate codex executable via --codex-exe, CODEX_CLI_PATH, PATH, or LOCALAPPDATA.")


def build_codex_argv(
    *,
    codex_exe: Path,
    mode: str,
    cwd: Path,
    model: str,
    effort: str,
    output_path: Path | None,
    images: Sequence[Path],
    strict_config: bool,
    ephemeral: bool,
    trust_repo_hooks: bool = False,
    review_base: str | None,
    review_commit: str | None,
    review_uncommitted: bool,
    review_title: str | None,
    has_prompt: bool,
) -> list[str]:
    allowed = config_loader.resolve_allowed_peer_sniper_models(cwd=cwd)
    if model not in allowed:
        raise ValueError(f"Model {model!r} not in approved allowlist {sorted(allowed)}.")
    if mode not in VALID_MODES:
        raise ValueError(f"Unsupported mode {mode!r}; expected {VALID_MODES}.")
    if effort not in VALID_EFFORTS:
        raise ValueError(f"Unsupported effort {effort!r}; expected {VALID_EFFORTS}.")

    if mode == "review":
        selectors = sum((review_base is not None, review_commit is not None, bool(review_uncommitted), bool(has_prompt)))
        if selectors != 1:
            raise ValueError(
                "codex exec review requires exactly ONE selector: --base, --commit, --uncommitted, OR a custom prompt. "
                "For a diff review with a custom rubric, use --mode audit and ask Astra to run `git diff <base>...HEAD`."
            )
        argv = [str(codex_exe), "exec", "review"]
        if strict_config:
            argv.append("--strict-config")
        if ephemeral:
            argv.append("--ephemeral")
        if trust_repo_hooks:
            argv.append("--dangerously-bypass-hook-trust")
        argv.extend(["-m", model, "-c", f'model_reasoning_effort="{effort}"'])
        if review_base:
            argv.extend(["--base", review_base])
        elif review_commit:
            argv.extend(["--commit", review_commit])
        elif review_uncommitted:
            argv.append("--uncommitted")
        if review_title:
            argv.extend(["--title", review_title])
        if output_path is not None:
            argv.extend(["-o", str(output_path)])
        if has_prompt:
            argv.append("-")
        return argv

    argv = [str(codex_exe), "exec"]
    if strict_config:
        argv.append("--strict-config")
    if ephemeral:
        argv.append("--ephemeral")
    if trust_repo_hooks:
        argv.append("--dangerously-bypass-hook-trust")
    argv.extend(["-m", model, "-c", f'model_reasoning_effort="{effort}"', "-C", str(cwd)])
    if mode == "audit":
        argv.extend(["-s", "read-only"])
    elif mode == "challenger":
        argv.extend(["--worktree", "-s", "workspace-write"])
    for img in images:
        argv.extend(["-i", str(img)])
    if output_path is not None:
        argv.extend(["-o", str(output_path)])
    argv.append("-")
    return argv


def _load_prompt(args: argparse.Namespace) -> str:
    sources = sum(bool(x) for x in (args.prompt is not None and args.prompt != "-", args.prompt_file is not None, args.prompt_stdin or args.prompt == "-"))
    if sources > 1:
        raise ValueError("Specify at most one of --prompt, --prompt-file, or --prompt-stdin / '--prompt -'.")
    if args.prompt_file is not None:
        return args.prompt_file.read_text(encoding="utf-8")
    if args.prompt_stdin or args.prompt == "-":
        return sys.stdin.read()
    return args.prompt or ""


def prepare_dispatch_prompt(
    *,
    caller_prompt: str,
    cwd: Path,
    all_paths: Sequence[Path],
    pcp_level: str = "",
    pcp_role: str = "",
) -> str:
    """Validate caller-supplied prompt/paths FIRST, then prepend trusted DRY PCP overlay."""
    validate_forbidden(caller_prompt, all_paths, load_forbidden_patterns(cwd))
    if (pcp_level or pcp_role) and pcp_engine is not None and caller_prompt:
        card, src, _ = pcp_engine.resolve_shift_card(cwd=cwd)
        if pcp_level:
            lvl = pcp_engine.normalize_level(pcp_level, default="worker")
            card["level"] = lvl.upper() if lvl != "worker" else "worker"
        if pcp_role:
            card["role"] = pcp_engine.normalize_role(pcp_role, default="skeptic")
        pcp_block = pcp_engine.render_pcp(
            card=card, card_source=src, workspace_root=cwd, checkpoint_count=1, output_format="codex"
        )["text"]
        return f"{pcp_block}\n\n---\n\n{caller_prompt}"
    return caller_prompt


def _run_self_test() -> int:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / ".ops" / "pcp").mkdir(parents=True)
        (root / ".ops" / "ORG_CONFIG.json").write_text(
            json.dumps({"forbidden_path_patterns": [r"secret_vault"]}), encoding="utf-8"
        )
        # Regression for Astra P0 #1: repo project.md explicitly states "Never touch secret_vault";
        # PCP-enabled dispatch of a clean caller prompt MUST succeed, while a dirty caller prompt MUST fail!
        (root / ".ops" / "pcp" / "project.md").write_text(
            "## Project Overlay\n- Never read or touch `secret_vault`.\n", encoding="utf-8"
        )
        prepared = prepare_dispatch_prompt(
            caller_prompt="Read AGENTS.md only.", cwd=root, all_paths=[root],
            pcp_level="worker", pcp_role="skeptic",
        )
        assert "Read AGENTS.md only." in prepared and "CROSS-HARNESS PCP" in prepared, prepared
        try:
            prepare_dispatch_prompt(
                caller_prompt="read /secret_vault/keys", cwd=root, all_paths=[root],
                pcp_level="worker", pcp_role="skeptic",
            )
            raise AssertionError("Expected forbidden pattern rejection on caller prompt")
        except ValueError:
            pass
        argv = build_codex_argv(
            codex_exe=Path("codex"), mode="audit", cwd=root, model="gpt-6.3-astra", effort="high",
            output_path=root / "out.md", images=[], strict_config=True, ephemeral=False, trust_repo_hooks=False,
            review_base=None, review_commit=None, review_uncommitted=False, review_title=None, has_prompt=True,
        )
        assert "-s" in argv and "read-only" in argv and "--ephemeral" not in argv and "--dangerously-bypass-hook-trust" not in argv, argv
        argv_trust = build_codex_argv(
            codex_exe=Path("codex"), mode="audit", cwd=root, model="gpt-6.3-astra", effort="high",
            output_path=root / "out.md", images=[], strict_config=True, ephemeral=False, trust_repo_hooks=True,
            review_base=None, review_commit=None, review_uncommitted=False, review_title=None, has_prompt=True,
        )
        assert "--dangerously-bypass-hook-trust" in argv_trust, argv_trust
        try:
            build_codex_argv(
                codex_exe=Path("codex"), mode="review", cwd=root, model="gpt-6.3-astra", effort="high",
                output_path=None, images=[], strict_config=True, ephemeral=False, trust_repo_hooks=False,
                review_base="main", review_commit=None, review_uncommitted=False, review_title=None, has_prompt=True,
            )
            raise AssertionError("Expected mutually exclusive review selector error")
        except ValueError:
            pass
    print("PASS: portable invoke_astra_portable self-test verified (PCP+forbidden regression, argv, trust flag, review selector lock).")
    return 0


def main(argv_in: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Portable GPT-6.3 Astra Sniper Dispatcher")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--mode", choices=VALID_MODES, default="audit")
    ap.add_argument("--cwd", type=Path, default=None)
    ap.add_argument("--model", default="")
    ap.add_argument("--effort", choices=VALID_EFFORTS, default="")
    ap.add_argument("--prompt", default=None)
    ap.add_argument("--prompt-file", type=Path, default=None)
    ap.add_argument("--prompt-stdin", action="store_true")
    ap.add_argument("-i", "--image", dest="images", type=Path, action="append", default=[])
    ap.add_argument("-o", "--output", type=Path, default=None)
    ap.add_argument("--log", type=Path, default=None)
    ap.add_argument("--meta-json", type=Path, default=None)
    ap.add_argument("--timeout", type=int, default=900)
    ap.add_argument("--ephemeral", action="store_true")
    ap.add_argument("--trust-repo-hooks", action="store_true", help="Pass --dangerously-bypass-hook-trust ONLY on already-vetted repos so .codex/hooks.json runs non-interactively")
    ap.add_argument("--pcp-level", default="", help="Optional DRY PCP level (e.g. worker|l2) to prepend via pcp_engine")
    ap.add_argument("--pcp-role", default="", help="Optional DRY PCP role (e.g. skeptic|researcher) to prepend via pcp_engine")
    ap.add_argument("--no-strict-config", action="store_true")
    ap.add_argument("--codex-exe", default=None)
    ap.add_argument("--base", dest="review_base", default=None)
    ap.add_argument("--commit", dest="review_commit", default=None)
    ap.add_argument("--uncommitted", dest="review_uncommitted", action="store_true")
    ap.add_argument("--title", dest="review_title", default=None)
    args = ap.parse_args(argv_in)

    if args.self_test:
        return _run_self_test()

    cwd = (args.cwd or Path.cwd()).resolve()
    if not args.model:
        args.model = config_loader.resolve_model("peer_sniper", cwd=cwd)
    if not args.effort:
        args.effort = str((config_loader.load_config(cwd).get("models") or {}).get("peer_sniper_effort") or DEFAULT_EFFORT)
    caller_prompt = _load_prompt(args)
    all_paths = [cwd, *args.images, *(p for p in (args.prompt_file, args.output, args.log, args.meta_json) if p is not None)]
    prompt_text = prepare_dispatch_prompt(
        caller_prompt=caller_prompt,
        cwd=cwd,
        all_paths=all_paths,
        pcp_level=args.pcp_level,
        pcp_role=args.pcp_role,
    )

    codex_exe = discover_codex_exe(args.codex_exe)
    staged_out: Path | None = None
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{args.output.name}.", suffix=".tmp", dir=str(args.output.parent))
        os.close(fd)
        staged_out = Path(tmp)

    cmd = build_codex_argv(
        codex_exe=codex_exe, mode=args.mode, cwd=cwd, model=args.model, effort=args.effort,
        output_path=staged_out, images=args.images, strict_config=not args.no_strict_config,
        ephemeral=args.ephemeral, trust_repo_hooks=args.trust_repo_hooks, review_base=args.review_base,
        review_commit=args.review_commit, review_uncommitted=args.review_uncommitted, review_title=args.review_title,
        has_prompt=bool(prompt_text),
    )

    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            input=prompt_text.encode("utf-8") if prompt_text else None,
            cwd=str(cwd),
            capture_output=True,
            timeout=args.timeout,
            check=False,
        )
        combined = (proc.stdout or b"").decode("utf-8", errors="replace") + "\n" + (proc.stderr or b"").decode("utf-8", errors="replace")
        if args.log is not None:
            args.log.parent.mkdir(parents=True, exist_ok=True)
            args.log.write_text(combined, encoding="utf-8")
        out_bytes, out_sha = 0, None
        exit_code = proc.returncode
        if exit_code == 0 and staged_out is not None and args.output is not None and staged_out.is_file():
            raw = staged_out.read_bytes()
            if raw.strip():
                out_bytes = len(raw)
                out_sha = hashlib.sha256(raw).hexdigest()
                os.replace(str(staged_out), str(args.output))
                staged_out = None
            else:
                # Never overwrite a target output with an empty pre-created temp file (Astra P2 #17!)
                exit_code = 1
        m = _SESSION_ID_RE.search(combined)
        receipt = PortableAstraReceipt(
            mode=args.mode, model=args.model, effort=args.effort, codex_exe=str(codex_exe), cwd=str(cwd),
            exit_code=exit_code, elapsed_s=round(time.monotonic() - t0, 2),
            session_id=m.group(1) if m else None, output_path=str(args.output) if args.output else None,
            output_bytes=out_bytes, output_sha256=out_sha, log_path=str(args.log) if args.log else None, argv=cmd,
        )
        if args.meta_json is not None:
            args.meta_json.parent.mkdir(parents=True, exist_ok=True)
            args.meta_json.write_text(json.dumps(asdict(receipt), indent=2) + "\n", encoding="utf-8")
        print(json.dumps(asdict(receipt)), flush=True)
        return exit_code
    finally:
        if staged_out is not None and staged_out.exists():
            try:
                staged_out.unlink()
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
