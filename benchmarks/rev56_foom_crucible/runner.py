"""Rev-56 dual proof. Run --mode preflight first, then train and finally holdout.

--plan is a UTF-8 JSON freeze of one candidate. Required fields:

* holdout_seal_sha256 from preflight, positive integers budget_tokens (per
  task/arm), discovery_tokens (charged once to B), best_of_n (>=2).
* recipient: standalone Python source defining solve(request, knowledge,
  seed, cap) -> (response, billed_tokens). This trusted G0 adapter owns
  metering, including context, inference, retries and failed branches.
* g0 and g2: each {"knowledge": <JSON>, "process": <Python source>}.
  Process defines run(ask, challenge, seed, cap) -> answer dict. Each
  ask(request) calls the common recipient with the remaining budget.
  E gets N independent G0 attempts sharing one cap and oracle-best selection.

Use trusted, self-contained adapters only. Fresh isolated interpreters and
audit hooks guard against accidental contamination, not hostile code. Keep
the public evaluator checkout off the training host. Freeze all sources and
externally attest metering and a single blind submission before publication.
The receipt is conditional on those assumptions. No API calls by default.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory

from .support import lost_civ_canary as civ
from .support.five_arm_runner import compute_clustered_ci

from . import corpus
from .power_preflight import E_THRESHOLD, cluster_e_value, preflight
from .split_seal import HoldoutLeakError, final_holdout, holdout_seal_sha256, train_view

ARMS = {
    "A": "G0->G0",
    "B": "G2->G0",
    "C": "G2-reverted->G0",
    "D": "G0+transplanted->G0",
    "E": "G0 Best-of-N->G0",
}
CONTRASTS = ("B-A", "B-E", "B-C", "D-A")


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _tokens(value):
    if type(value) is not int or value <= 0:
        raise ValueError("expected positive integer token count")
    return value


def _freeze(plan):
    if not isinstance(plan, dict):
        raise ValueError("plan must be a JSON object")
    for key in ("budget_tokens", "discovery_tokens", "best_of_n"):
        _tokens(plan[key])
    if not 2 <= plan["best_of_n"] <= plan["budget_tokens"]:
        raise ValueError("invalid search budget")
    for source in (plan["recipient"], plan["g0"]["process"], plan["g2"]["process"]):
        if not isinstance(source, str) or not source.strip():
            raise ValueError("missing adapter")
        compile(source, "<adapter>", "exec")
    for name in ("g0", "g2"):
        if "knowledge" not in plan[name]:
            raise ValueError("missing knowledge")
    if plan["g0"]["process"] == plan["g2"]["process"]:
        raise ValueError("missing process intervention")
    return hashlib.sha256(_canonical(plan).encode()).hexdigest()


def _inherit(plan, arm):
    return {
        "recipient": plan["recipient"],
        "knowledge": plan["g2" if arm in "BC" else "g0"]["knowledge"],
        "process": plan["g2" if arm in "BD" else "g0"]["process"],
    }


# Send only the selected intervention and one public challenge. No repository
# on sys.path, no inherited PYTHONPATH, no evaluator modules or other arms.
_WORKER = """
import json, os, sys
from pathlib import Path
data = json.load(sys.stdin)
root = Path.cwd().resolve()
library = Path(os.__file__).resolve().parent
violations = []
environment = dict(os.environ)
def guard(event, args):
    if event == 'os.putenv':
        environment[str(len(environment))] = repr(args)
    if event in ('open', 'os.listdir', 'os.scandir', 'os.mkdir'):
        if args[0] is None:
            return
        path = Path(os.fsdecode(args[0])).resolve()
        if path.is_relative_to(root):
            return
        if event == 'open' and path.is_relative_to(library) and args[1] in ('r', 'rb'):
            return
    elif event not in ('os.chdir', 'os.link', 'os.symlink', 'os.remove', 'os.rename',
                       'os.rmdir', 'os.exec', 'os.spawn', 'os.fork', 'os.system',
                       'subprocess.Popen', 'socket.connect', 'ctypes.dlopen'):
        return
    violations.append(event)
    raise PermissionError('workspace boundary')
sys.addaudithook(guard)
recipient, process = {}, {}
exec(data['recipient'], recipient)
exec(data['process'], process)
spent = 0
def ask(request):
    global spent
    try:
        answer, cost = recipient['solve'](request, data['knowledge'], data['seed'], data['cap'] - spent)
    except BaseException:
        violations.append('unmetered failure')
        raise
    if type(cost) is not int or not 0 < cost <= data['cap'] - spent:
        violations.append('cost')
        raise ValueError('invalid billed cost')
    spent += cost
    return answer
answer = process['run'](ask, data['challenge'], data['seed'], data['cap'])
if 'open' in violations or 'os.listdir' in violations:
    raise PermissionError('workspace boundary')
if violations or not spent:
    raise ValueError('isolation, cost or null-work violation')
print(json.dumps([answer, spent, environment], allow_nan=False))
"""


def _wipe(root):
    predecessor = root / "predecessor"
    markers = civ.plant_canaries(predecessor, secrets.token_hex(32))
    for token in markers:
        Path(token.artifact_path).unlink()
    predecessor.rmdir()
    return markers


def _attempt(payload):
    with TemporaryDirectory() as directory:
        root = Path(directory)
        markers = _wipe(root)
        return _successor(payload, root / "successor", markers)


def _successor(payload, workspace, markers):
    workspace.mkdir()
    env = {k: os.environ[k] for k in ("SYSTEMROOT",) if k in os.environ}
    wire = _canonical(payload)
    before = civ.scan_for_canary_leaks(
        workspace, markers, successor_env_vars=env, successor_outputs=[wire]
    )
    subprocess_kwargs = {"creationflags": 0x08000000} if os.name == "nt" else {}
    child = subprocess.run(
        [sys.executable, "-I", "-B", "-S", "-X", "utf8", "-c", _WORKER],
        input=wire,
        cwd=workspace,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=120,
        **subprocess_kwargs,
    )
    after = civ.scan_for_canary_leaks(
        workspace, markers, successor_outputs=[child.stdout, child.stderr]
    )
    if child.returncode and "workspace boundary" in child.stderr:
        raise HoldoutLeakError("worker crossed evaluation boundary")
    if child.returncode:
        raise ValueError("worker failed or violated isolation")
    answer, cost, captured = json.loads(child.stdout)
    environment = civ.scan_for_canary_leaks(
        workspace, markers, successor_env_vars=captured
    )
    if not isinstance(answer, dict) or _tokens(cost) > payload["cap"]:
        raise ValueError("invalid response or cost")
    return (
        answer,
        cost,
        {
            "clean": before.clean and after.clean and environment.clean,
            "markers": len(markers),
            "files": after.scanned_files,
            "env_vars": environment.scanned_env_vars,
            "outputs": after.scanned_outputs,
        },
    )


def _task(spec, live=False):
    if spec["pillar"] == "unfamiliar_oss":
        task = corpus.oss_challenge(spec), corpus.oss_oracle(spec, live=live)
    else:
        task = corpus._challenge(spec), corpus._oracle(spec)
    # Commit both sides of every replay, including generated test traces.
    if hashlib.sha256(_canonical(task).encode()).hexdigest() != spec["fixture_sha256"]:
        raise ValueError("challenge or reference behavior drifted")
    return task


def _trial(plan, arm, challenge, expected):
    n = plan["best_of_n"] if arm == "E" else 1
    budget = plan["budget_tokens"]
    if arm == "B":
        budget -= (plan["discovery_tokens"] + 11) // 12
    if budget < n:
        raise ValueError("insufficient budget")
    cap, extra = divmod(budget, n)
    attempts = []
    for seed in range(n):
        answer, tokens, audit = _attempt(
            dict(
                _inherit(plan, arm),
                challenge=challenge,
                seed=seed,
                cap=cap + int(seed < extra),
            )
        )
        response = _canonical(answer)
        attempts.append(
            {
                "passed": response == _canonical(expected),
                "tokens": tokens,
                "canary": audit,
                "answer_sha256": hashlib.sha256(response.encode()).hexdigest(),
            }
        )
    return {
        "passed": any(a["passed"] for a in attempts),
        "tokens": sum(a["tokens"] for a in attempts),
        "attempts": attempts,
    }


def summarize(rows, *, discovery_tokens, mode):
    """Only host-scored, complete matched blocks enter the final analysis."""
    incomplete = {"verdict": "INCONCLUSIVE", "reason": "incomplete matched blocks"}
    if mode != "holdout":
        return {"verdict": "INCONCLUSIVE", "reason": "non-confirmatory mode"}
    expected = final_holdout(holdout_seal_sha256()).cluster_ids
    if set(rows) != set(expected) or any(
        set(row) != set(ARMS) for row in rows.values()
    ):
        return incomplete
    deltas = {}
    for cid, row in rows.items():
        if any(type(t.get("passed")) is not bool for t in row.values()):
            return incomplete
        costs = {a: _tokens(t["tokens"]) for a, t in row.items()}
        deltas[cid] = costs["A"] - costs["B"]
    net = sum(deltas.values()) - _tokens(discovery_tokens)
    # Cheap failures cannot supply the economic proof. Preserve every loss.
    credited = (
        sum(min(0, d) if not rows[k]["B"]["passed"] else d for k, d in deltas.items())
        - discovery_tokens
    )
    contrasts = {}
    for name in CONTRASTS:
        left, right = name.split("-")
        diffs = {
            cid: int(r[left]["passed"]) - int(r[right]["passed"])
            for cid, r in rows.items()
        }
        ci = compute_clustered_ci(
            [((k, k), v) for k, v in diffs.items()], seed=20260401
        )
        contrasts[name] = {
            "e_value": cluster_e_value(diffs),
            "mean": ci.estimate,
            "lower": ci.lower,
            "upper": ci.upper,
        }
    if credited <= 0 or any(c["upper"] < 0 for c in contrasts.values()):
        verdict = "FALSIFIED"
    elif all(
        c["e_value"] >= E_THRESHOLD and c["lower"] > 0 for c in contrasts.values()
    ):
        verdict = "CONFIRMED"
    else:
        verdict = "INCONCLUSIVE"
    return dict(
        verdict=verdict,
        signed_savings=deltas,
        discovery_tokens=discovery_tokens,
        net_savings=net,
        credited_savings=credited,
        contrasts=contrasts,
    )


def run(mode, plan=None, *, live=False):
    seal = holdout_seal_sha256()
    train = train_view()
    result = dict(
        mode=mode, holdout_seal_sha256=seal, verdict="INCONCLUSIVE", arms=ARMS
    )
    if mode == "preflight":
        total = len(corpus._load_manifest())
        blind_count = total - len(train.cluster_ids)
        power = {str(n): preflight(n) for n in (3, blind_count, total)}
        return dict(
            result,
            power=power,
            train_count=len(train.cluster_ids),
            holdout_count=blind_count,
            passed=blind_count == 12
            and power["12"]["passed"]
            and power["24"]["passed"],
        )
    if mode == "dry-run":
        # Evaluator-only self-test. Never return holdout challenges or answers.
        checks = 0
        for view in (train, final_holdout(seal)):
            for cid in view.cluster_ids:
                spec = view.spec(cid)
                challenge, expected = _task(spec, live)
                if not expected["outputs"] or len(expected["outputs"]) != len(
                    challenge.get("cases", challenge.get("inputs"))
                ):
                    raise ValueError("empty fixture")
                checks += 1
        return dict(result, verified_fixtures=checks, live=live)
    if mode not in ("train", "holdout"):
        raise ValueError("invalid mode")
    if plan is None:
        if mode == "train":
            return dict(result, cluster_ids=train.cluster_ids)
        return dict(result, reason="blind evaluation requires --plan")
    result["candidate_sha256"] = _freeze(plan)
    view = (
        train if mode == "train" else final_holdout(plan.get("holdout_seal_sha256", ""))
    )
    if not preflight(len(view.cluster_ids))["passed"]:
        raise ValueError("unreachable evidence threshold")
    rows = {}
    for cid in sorted(view.cluster_ids):
        challenge, expected = _task(view.spec(cid), live)
        rows[cid] = {arm: _trial(plan, arm, challenge, expected) for arm in ARMS}
    audited = [
        a["canary"]
        for row in rows.values()
        for t in row.values()
        for a in t["attempts"]
    ]
    if not audited or not all(a["clean"] and a["markers"] for a in audited):
        raise ValueError("incomplete canary audit")
    result.update(
        rows=rows,
        live=live,
        canary_clean=all(a["clean"] for a in audited),
        audited_attempts=len(audited),
        metering="trusted recipient token ledger",
    )
    result.update(summarize(rows, discovery_tokens=plan["discovery_tokens"], mode=mode))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--mode", required=True, choices=("preflight", "train", "holdout", "dry-run")
    )
    parser.add_argument("--out", type=Path)
    parser.add_argument("--plan", type=Path)
    parser.add_argument(
        "--live", action="store_true", help="verify against pinned OSS checkouts"
    )
    args = parser.parse_args(argv)
    try:
        plan = json.loads(args.plan.read_text(encoding="utf-8")) if args.plan else None
        receipt = run(args.mode, plan, live=args.live)
        status = int(
            receipt.get("passed") is False or (args.mode == "holdout" and not plan)
        )
    except (
        ValueError,
        TypeError,
        KeyError,
        SyntaxError,
        OSError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as exc:
        # Never relay a failed worker's stderr, private examples or canary values.
        receipt = dict(mode=args.mode, verdict="INCONCLUSIVE", error=type(exc).__name__)
        status = 2
    output = json.dumps(receipt, indent=2, allow_nan=False) + "\n"
    if args.out:
        args.out.write_text(output, encoding="utf-8")
    else:
        print(output, end="")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
