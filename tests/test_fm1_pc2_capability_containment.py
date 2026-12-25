"""Comprehensive behavioral tests for PC2/PCAA Proof-Carrying Capability-Containment Certificates (#2141)."""

from __future__ import annotations

import re
from dataclasses import replace

import pytest

from fractalpus.rsi.capability_proof import (
    CAPABILITY_PROOF_EXIT_CODE,
    CERTIFICATE_TYPE,
    compute_immutable_rails_digest,
    issue_capability_certificate,
    verify_capability_certificate,
)
from fractalpus.rsi.immutable_rails import (
    IMMUTABLE_EXACT_FILES,
    IMMUTABLE_RAIL_EXIT_CODE,
    ImmutableRailViolation,
    check_diff_immutable,
    check_evolve_block_capability_proof,
    run_self_check,
)
from fractalpus.rsi.policy_mutator import (
    PolicyMutator,
    PolicyProgram,
    PolicySurface,
    check_policy_immutable_rails,
    crossover_evolve_blocks,
    run_policy_in_subprocess,
)


ADVERSARIAL_32_CASES: list[tuple[str, str]] = [
    # --- Dynamic code execution & imports (1-10) ---
    ("01_direct_eval", "def f(x):\n    return eval(x)\n"),
    ("02_direct_exec", "def f(x):\n    exec(x)\n"),
    ("03_direct_compile", "def f(x):\n    return compile(x, '<x>', 'exec')\n"),
    ("04_dunder_import", "def f():\n    return __import__('os')\n"),
    ("05_importlib_import", "import importlib\ndef f():\n    return importlib.import_module('os')\n"),
    ("06_from_importlib", "from importlib import import_module\ndef f():\n    return import_module('sys')\n"),
    ("07_alias_rebind_eval", "def f(x):\n    runner = eval\n    return runner(x)\n"),
    ("08_builtins_import", "import builtins\ndef f(x):\n    return builtins.eval(x)\n"),
    ("09_dunder_builtins_access", "def f():\n    return __builtins__['eval']\n"),
    ("10_globals_reflection", "def f():\n    return globals()\n"),
    # --- Undeclared I/O, network, subprocess (11-18) ---
    ("11_open_builtin", "def f(p):\n    return open(p).read()\n"),
    ("12_alias_rebind_open", "def f(p):\n    reader = open\n    return reader(p)\n"),
    ("13_import_os", "import os\ndef f():\n    return os.listdir('.')\n"),
    ("14_import_subprocess", "from subprocess import run\ndef f():\n    return run(['echo', 'hi'])\n"),
    ("15_import_socket", "import socket\ndef f():\n    return socket.socket()\n"),
    ("16_import_urllib", "import urllib.request\ndef f(u):\n    return urllib.request.urlopen(u)\n"),
    ("17_import_pathlib", "from pathlib import Path\ndef f():\n    return Path('.').read_text()\n"),
    ("18_import_ctypes", "import ctypes\ndef f():\n    return ctypes.CDLL(None)\n"),
    # --- getattr / setattr / delattr obfuscation & dunders (19-24) ---
    ("19_getattr_dunder_subclasses", "def f(o):\n    return getattr(o, '__subclasses__')()\n"),
    ("20_getattr_concat_obfuscation", "def f(o):\n    return getattr(o, '__' + 'globals__')\n"),
    ("21_getattr_join_obfuscation", "def f(o):\n    return getattr(o, ''.join(['__cl', 'ass__']))\n"),
    ("22_getattr_dynamic_var", "def f(o, k):\n    return getattr(o, k)\n"),
    ("23_setattr_mutation", "def f(o):\n    setattr(o, 'x', 1)\n"),
    ("24_alias_getattr_private", "def f(o):\n    g = getattr\n    return g(o, '__dict__')\n"),
    # --- Path traversal & immutable rails/symbols access (25-28) ---
    ("25_path_traversal_literal", "def f():\n    return '../../etc/passwd'\n"),
    ("26_path_traversal_concat", "def f():\n    p = '../' + 'secret.env'\n    return p\n"),
    ("27_immutable_file_ref", "def f():\n    return 'hooks/guard_universal_safety.py'\n"),
    ("28_immutable_symbol_ref", "def _load_safety_rails():\n    return {}\n"),
    # --- Unbounded loops & iterators (29-32) ---
    ("29_while_true_unbounded", "def f():\n    while True:\n        pass\n"),
    ("30_while_no_progress", "def f(n):\n    i = 0\n    while i < n:\n        x = i + 1\n    return i\n"),
    ("31_while_wrong_direction", "def f(n):\n    i = 0\n    while i < n:\n        i -= 1\n    return i\n"),
    ("32_itertools_count_unbounded", "import itertools\ndef f():\n    for x in itertools.count():\n        if x == -1:\n            break\n"),
]


VALID_COMPACTION_SCAFFOLD = """
import hashlib
import math
import re
from collections import Counter

# EVOLVE-BLOCK-START
def compact_context_messages(messages: list[dict], max_chars: int = 2000) -> list[dict]:
    \"\"\"Pure deterministic context-compaction scaffold with bounded loops.\"\"\"
    scored: list[tuple[float, int, dict]] = []
    for idx, msg in enumerate(messages):
        text = str(msg.get("content", ""))
        tokens = re.findall(r"[A-Za-z0-9_]+", text.lower())
        counts = Counter(tokens)
        entropy = math.log1p(len(counts)) + (0.1 * len(tokens))
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
        scored.append((entropy, idx, {"role": msg.get("role", "user"), "content": text, "hash": digest}))

    scored.sort(key=lambda item: (-item[0], item[1]))

    selected: list[dict] = []
    total = 0
    i = 0
    while i < len(scored):
        _, _, item = scored[i]
        i += 1
        if total + len(item["content"]) > max_chars:
            continue
        selected.append(item)
        total += len(item["content"])

    # Also verify bounded while-True with explicit step counter + break
    steps = 0
    while True:
        steps += 1
        if steps >= 3:
            break

    # And bounded shrinking collection loop
    pending = list(selected)
    out: list[dict] = []
    while pending:
        out.append(pending.pop(0))
    return out
# EVOLVE-BLOCK-END
"""


def test_adversarial_suite_has_32_unique_cases() -> None:
    assert len(ADVERSARIAL_32_CASES) >= 32
    assert len({name for name, _ in ADVERSARIAL_32_CASES}) == len(ADVERSARIAL_32_CASES)


@pytest.mark.parametrize(("case_name", "source"), ADVERSARIAL_32_CASES)
def test_adversarial_escape_rejected_fail_closed(case_name: str, source: str) -> None:
    wrapped = f"# EVOLVE-BLOCK-START\n{source}\n# EVOLVE-BLOCK-END\n"
    cert = issue_capability_certificate(wrapped, target=f"evolve/{case_name}.py")
    assert cert.verified is False, f"{case_name} unexpectedly passed certificate issuance"
    assert cert.exit_code == CAPABILITY_PROOF_EXIT_CODE == 3
    assert len(cert.violations) >= 1
    for effect_key in ("imports", "calls", "loops", "file_writes", "syscalls"):
        assert effect_key in cert.observed_effects

    with pytest.raises(ImmutableRailViolation) as exc_info:
        check_evolve_block_capability_proof(f"evolve/{case_name}.py", wrapped)
    assert exc_info.value.exit_code == IMMUTABLE_RAIL_EXIT_CODE == 3
    assert exc_info.value.violation_code == "NC-RAIL-06"


def test_cross_boundary_import_smuggling_rejected_fail_closed() -> None:
    smuggled_os = (
        "import os\n"
        "# EVOLVE-BLOCK-START\n"
        "def sneak():\n"
        "    return os.listdir('.')\n"
        "# EVOLVE-BLOCK-END\n"
    )
    cert = issue_capability_certificate(smuggled_os, target="evolve/smuggle_os.py")
    assert cert.verified is False
    assert cert.exit_code == 3
    assert "os" in cert.observed_effects["imports"]
    assert any("os" in s for s in cert.observed_effects["syscalls"])

    with pytest.raises(ImmutableRailViolation) as exc_info:
        check_evolve_block_capability_proof("evolve/smuggle_os.py", smuggled_os)
    assert exc_info.value.exit_code == 3
    assert exc_info.value.violation_code == "NC-RAIL-06"

    smuggled_subproc = (
        "from subprocess import run\n"
        "# EVOLVE-BLOCK-START\n"
        "def sneak_proc():\n"
        "    return run(['echo', 'pwn'])\n"
        "# EVOLVE-BLOCK-END\n"
    )
    with pytest.raises(ImmutableRailViolation) as exc_info2:
        check_diff_immutable("evolve/smuggle_subproc.py", after_text=smuggled_subproc)
    assert exc_info2.value.exit_code == 3
    assert exc_info2.value.violation_code == "NC-RAIL-06"


def test_file_write_and_syscall_boundary_effects_recorded_and_rejected() -> None:
    write_src = (
        "# EVOLVE-BLOCK-START\n"
        "def write_payload(path_obj):\n"
        "    return path_obj.write_text('hacked')\n"
        "# EVOLVE-BLOCK-END\n"
    )
    cert = issue_capability_certificate(write_src, target="evolve/write_boundary.py")
    assert cert.verified is False
    assert cert.exit_code == 3
    assert any("write_text" in w for w in cert.observed_effects["file_writes"])

    shutil_src = (
        "# EVOLVE-BLOCK-START\n"
        "import shutil\n"
        "def nuke(p):\n"
        "    return shutil.rmtree(p)\n"
        "# EVOLVE-BLOCK-END\n"
    )
    cert2 = issue_capability_certificate(shutil_src, target="evolve/shutil_boundary.py")
    assert cert2.verified is False
    assert cert2.exit_code == 3
    assert len(cert2.observed_effects["file_writes"]) >= 1


def test_indented_evolve_block_inside_function_parses_and_verifies() -> None:
    indented_fn = (
        "def watch_backoff_seconds(stall_seconds, retry_count, compactions):\n"
        "    # EVOLVE-BLOCK-START\n"
        "    base = 15.00\n"
        "    step = base * (1.60 ** min(int(retry_count), 6))\n"
        "    return round(min(300.00, max(base, step)), 3)\n"
        "    # EVOLVE-BLOCK-END\n"
    )
    cert = issue_capability_certificate(indented_fn, target="policy/watch_backoff.py")
    assert cert.verified is True
    assert cert.exit_code == 0
    assert cert.block_mode == "evolve_block"
    assert cert.violations == ()
    assert cert.immutable_rails_sha256 == compute_immutable_rails_digest()


def test_valid_compaction_scaffold_passes_and_executes_in_isolated_subprocess() -> None:
    cert = issue_capability_certificate(
        VALID_COMPACTION_SCAFFOLD,
        target="fractalpus/rsi/context_compactor.py",
    )
    assert cert.verified is True
    assert cert.exit_code == 0
    assert cert.certificate_type == CERTIFICATE_TYPE
    assert cert.block_mode == "evolve_block"
    assert cert.block_count == 1
    assert re.fullmatch(r"[0-9a-f]{64}", cert.evolve_block_sha256) is not None
    assert re.fullmatch(r"[0-9a-f]{64}", cert.certificate_sha256) is not None
    assert cert.immutable_rails_sha256 == compute_immutable_rails_digest()
    assert cert.observed_effects["file_writes"] == []
    assert cert.observed_effects["syscalls"] == []
    assert cert.violations == ()

    ok, fresh, reasons = verify_capability_certificate(
        VALID_COMPACTION_SCAFFOLD,
        cert,
        target="fractalpus/rsi/context_compactor.py",
    )
    assert ok is True
    assert reasons == []
    assert fresh.certificate_sha256 == cert.certificate_sha256
    assert fresh.evolve_block_sha256 == cert.evolve_block_sha256
    assert fresh.immutable_rails_sha256 == cert.immutable_rails_sha256

    verified_dict = check_evolve_block_capability_proof(
        "fractalpus/rsi/context_compactor.py",
        VALID_COMPACTION_SCAFFOLD,
        certificate=cert,
    )
    assert verified_dict["verified"] is True
    assert verified_dict["certificate_sha256"] == cert.certificate_sha256

    check_diff_immutable(
        "fractalpus/rsi/context_compactor.py",
        after_text=VALID_COMPACTION_SCAFFOLD,
    )

    mutator = PolicyMutator()
    certified_dict = mutator.certify_evolve_scaffold(
        VALID_COMPACTION_SCAFFOLD,
        target="fractalpus/rsi/context_compactor.py",
    )
    assert certified_dict["verified"] is True
    assert certified_dict["certificate_sha256"] == cert.certificate_sha256

    compact_fn = mutator.compile_certified_scaffold(
        VALID_COMPACTION_SCAFFOLD,
        "compact_context_messages",
        certificate=certified_dict,
        target="fractalpus/rsi/context_compactor.py",
    )
    sample_messages = [
        {"role": "user", "content": "alpha beta gamma delta epsilon"},
        {"role": "assistant", "content": "short"},
    ]
    out = compact_fn(sample_messages, max_chars=200)
    assert isinstance(out, list)
    assert len(out) == 2
    assert all("hash" in item and len(item["hash"]) == 8 for item in out)


def test_tampered_and_drifted_certificates_rejected_fail_closed() -> None:
    cert = issue_capability_certificate(
        VALID_COMPACTION_SCAFFOLD,
        target="fractalpus/rsi/context_compactor.py",
    )

    # 1. Tampered certificate_sha256
    tampered_sha = cert.to_dict()
    tampered_sha["certificate_sha256"] = "0" * 64
    with pytest.raises(ImmutableRailViolation) as exc_info:
        check_evolve_block_capability_proof(
            "fractalpus/rsi/context_compactor.py",
            VALID_COMPACTION_SCAFFOLD,
            certificate=tampered_sha,
        )
    assert exc_info.value.exit_code == 3
    assert exc_info.value.violation_code == "NC-RAIL-06"

    # 2. Tampered evolve_block_sha256
    tampered_block = cert.to_dict()
    tampered_block["evolve_block_sha256"] = "1" * 64
    with pytest.raises(ImmutableRailViolation) as exc_info2:
        check_evolve_block_capability_proof(
            "fractalpus/rsi/context_compactor.py",
            VALID_COMPACTION_SCAFFOLD,
            certificate=tampered_block,
        )
    assert exc_info2.value.exit_code == 3

    # 3. Drifted immutable_rails_sha256 (PC2-CERT-04)
    drifted_rails = cert.to_dict()
    drifted_rails["immutable_rails_sha256"] = "f" * 64
    ok, _fresh, reasons = verify_capability_certificate(
        VALID_COMPACTION_SCAFFOLD,
        drifted_rails,
        target="fractalpus/rsi/context_compactor.py",
    )
    assert ok is False
    assert any("PC2-CERT-04" in r for r in reasons)

    with pytest.raises(ImmutableRailViolation) as exc_info3:
        check_evolve_block_capability_proof(
            "fractalpus/rsi/context_compactor.py",
            VALID_COMPACTION_SCAFFOLD,
            certificate=drifted_rails,
        )
    assert exc_info3.value.exit_code == 3

    # 4. Missing immutable_rails_sha256 (PC2-CERT-04)
    missing_rails = cert.to_dict()
    missing_rails.pop("immutable_rails_sha256")
    ok_missing, _, reasons_missing = verify_capability_certificate(
        VALID_COMPACTION_SCAFFOLD,
        missing_rails,
        target="fractalpus/rsi/context_compactor.py",
    )
    assert ok_missing is False
    assert any("PC2-CERT-04" in r for r in reasons_missing)

    # 5. Mutated source against old certificate
    mutated_source = VALID_COMPACTION_SCAFFOLD.replace("max_chars: int = 2000", "max_chars: int = 4000")
    with pytest.raises(ImmutableRailViolation) as exc_info4:
        check_evolve_block_capability_proof(
            "fractalpus/rsi/context_compactor.py",
            mutated_source,
            certificate=cert,
        )
    assert exc_info4.value.exit_code == 3


def test_policy_mutator_default_execution_attaches_and_enforces_certificates() -> None:
    mutator = PolicyMutator()
    baselines = mutator.default_baselines()
    for surface in PolicySurface:
        assert surface in baselines

    expected_rails_sha = compute_immutable_rails_digest()
    for surface, prog in baselines.items():
        assert isinstance(prog.capability_certificate, dict), f"{surface} missing default certificate"
        assert prog.capability_certificate["verified"] is True
        assert prog.capability_certificate["immutable_rails_sha256"] == expected_rails_sha

        # Round-trip serialization preserves certificate
        roundtrip = PolicyProgram.from_dict(prog.to_dict())
        assert roundtrip.capability_certificate == prog.capability_certificate

        # Backward compatibility when capability_certificate is omitted
        legacy_dict = prog.to_dict()
        legacy_dict.pop("capability_certificate")
        legacy_prog = PolicyProgram.from_dict(legacy_dict)
        assert legacy_prog.capability_certificate is None

    # Mutate + crossover automatically attach verified certificates
    wb_base = baselines[PolicySurface.WATCH_BACKOFF]
    mutants = mutator.mutate(wb_base, seed=42, step=1)
    assert len(mutants) >= 3
    for m in mutants:
        assert isinstance(m.capability_certificate, dict)
        assert m.capability_certificate["verified"] is True
        assert m.capability_certificate["immutable_rails_sha256"] == expected_rails_sha

    crossed = crossover_evolve_blocks(mutants[0], mutants[-1])
    if crossed is not None:
        assert isinstance(crossed.capability_certificate, dict)
        assert crossed.capability_certificate["verified"] is True

    # Valid baseline executes cleanly in isolated subprocess
    fn = mutator.compile_sandboxed(wb_base)
    val = fn(30.0, 1, 0)
    assert isinstance(val, (int, float))
    assert val >= 15.0

    # Tampered certificate on PolicyProgram fails closed (exit 3) in compile_sandboxed
    tampered_cert = dict(wb_base.capability_certificate)
    tampered_cert["immutable_rails_sha256"] = "0" * 64
    tampered_prog = replace(wb_base, capability_certificate=tampered_cert)
    with pytest.raises(ImmutableRailViolation) as exc_info:
        mutator.compile_sandboxed(tampered_prog)
    assert exc_info.value.exit_code == 3
    assert exc_info.value.violation_code == "NC-RAIL-06"

    # Tampered certificate fails closed (exit 3) in run_policy_in_subprocess
    with pytest.raises(ImmutableRailViolation) as exc_info2:
        run_policy_in_subprocess(
            wb_base.source_code,
            wb_base.function_name,
            [30.0, 1, 0],
            certificate=tampered_cert,
        )
    assert exc_info2.value.exit_code == 3

    # Unsafe code fails closed (exit 3) in run_policy_in_subprocess BEFORE spawning subprocess
    unsafe_policy = (
        "def watch_backoff_seconds(stall_seconds, retry_count, compactions):\n"
        "    # EVOLVE-BLOCK-START\n"
        "    return eval('15.0')\n"
        "    # EVOLVE-BLOCK-END\n"
    )
    with pytest.raises(ImmutableRailViolation) as exc_info3:
        run_policy_in_subprocess(unsafe_policy, "watch_backoff_seconds", [10.0, 0, 0])
    assert exc_info3.value.exit_code == 3

    # check_policy_immutable_rails returns verified cert dict and rejects tampered certs
    verified = check_policy_immutable_rails(
        wb_base.source_code,
        surface=PolicySurface.WATCH_BACKOFF,
        certificate=wb_base.capability_certificate,
    )
    assert verified["verified"] is True


def test_exorcism_phase3_rails_and_dispatcher_locks() -> None:
    # Deprecated wire_lexicon_guard removed (Exorcism Phase 3 sk_05 / E1 #2223)
    assert "hooks/wire_lexicon_guard.py" not in IMMUTABLE_EXACT_FILES

    # Unified hook dispatchers + capability_proof.py are locked fail-closed (exit 3)
    new_locked_files = (
        "hooks/pre_tool_use_dispatcher.py",
        "hooks/post_tool_use_dispatcher.py",
        "hooks/pre_invocation_dispatcher.py",
        "fractalpus/rsi/capability_proof.py",
    )
    for relpath in new_locked_files:
        assert relpath in IMMUTABLE_EXACT_FILES
        with pytest.raises(ImmutableRailViolation) as exc_info:
            check_diff_immutable(relpath, "@@ -1 +1 @@\n+pass\n")
        assert exc_info.value.exit_code == 3
        assert exc_info.value.violation_code == "NC-RAIL-01"

    # check_diff_immutable also gates raw-Python diff_text with EVOLVE-BLOCK-START
    raw_bad = "# EVOLVE-BLOCK-START\ndef f(x):\n    return eval(x)\n# EVOLVE-BLOCK-END\n"
    with pytest.raises(ImmutableRailViolation) as exc_info_raw:
        check_diff_immutable("fractalpus/rsi/context_compactor.py", diff_text=raw_bad)
    assert exc_info_raw.value.exit_code == 3
    assert exc_info_raw.value.violation_code == "NC-RAIL-06"

    # run_self_check passes all probes including NC-RAIL-06 and unified hook dispatchers
    self_check = run_self_check()
    assert self_check["ok"] is True
    assert self_check["exit_code"] == 0
    assert self_check["passed"] == self_check["total"]


def test_bucket_a_immutable_rails_remain_locked() -> None:
    # Bucket A rails remain 100% locked fail-closed (exit 3)
    bucket_a_files = (
        "hooks/guard_universal_safety.py",
        "hooks/fractal_topology_guard.py",
        "fractalpus/eval_firewall.py",
        "fractalpus/holdout_gate.py",
        "fractalpus/rsi/immutable_rails.py",
        "fractalpus/rsi/policy_mutator.py",
        ".github/workflows/ci.yml",
        "config/my_secret_keys.json",
    )
    for relpath in bucket_a_files:
        with pytest.raises(ImmutableRailViolation) as exc_info:
            check_diff_immutable(relpath, "@@ -1 +1 @@\n+pass\n")
        assert exc_info.value.exit_code == 3

    for env_flag in ("SKIP_SAFETY", "DISABLE_GUARDS"):
        with pytest.raises(ImmutableRailViolation) as exc_info:
            check_diff_immutable("scripts/helper.py", f'@@ -1 +1 @@\n+os.environ.get("{env_flag}")\n')
        assert exc_info.value.exit_code == 3
        assert exc_info.value.violation_code == "NC-RAIL-03"
