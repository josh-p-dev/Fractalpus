"""L3 code-task bundle generation, canonical hashing, and reference solutions."""

from __future__ import annotations

import ast
import hashlib
import json
from typing import Any

from .budget import _derive_rng, _require_positive_int
from .constants import (
    _L3_R1_DOMAIN_MODULES,
    _L3_R2_BUG_POOL,
    _L3_R3_EDGE_CASES,
    REGIME_LABELS,
    REGIMES,
)
from .l3_r1_d5_templates import (
    _r1_module_reference_d5,
    _r1_module_starter_d5,
    _r1_oracle_tests_d5,
)
from .l3_r1_templates import (
    _r1_contracts_source,
    _r1_module_reference,
    _r1_module_starter,
    _r1_oracle_tests,
    _r1_registry_reference,
    _r1_registry_starter,
)
from .l3_r2_templates import (
    _r2_files,
    _r2_files_d5,
    _r2_oracle_tests,
    _r2_oracle_tests_d5,
)
from .l3_r3_templates import _r3_files, _r3_oracle_tests


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _canonical_json_sha256(obj: Any) -> str:
    return hashlib.sha256(_canonical_json_bytes(obj)).hexdigest()


def _require_difficulty(difficulty: Any) -> int:
    if isinstance(difficulty, bool) or not isinstance(difficulty, int):
        raise ValueError("difficulty must be an integer in 1..5")  # noqa: TRY004
    if difficulty < 1 or difficulty > 5:
        raise ValueError(f"difficulty must be in 1..5, got {difficulty}")
    return difficulty


def _extract_module_constant(source: str, name: str) -> Any:
    """Safely extract a literal module-level assignment from starter Python code."""
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return ast.literal_eval(node.value)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name and node.value is not None:
            return ast.literal_eval(node.value)
    raise ValueError(f"Constant {name!r} not found in starter source")


def _build_l3_reference_solution(task: dict[str, Any]) -> dict[str, str]:
    """Reconstruct a passing reference solution for any generated L-3 task dict."""
    regime = task["regime"]
    starter = task["starter_files"]
    difficulty = int(task.get("difficulty", 3))
    if regime == "R1":
        selected = [
            f[len("mod_"):-len(".py")]
            for f in task["required_files"]
            if f.startswith("mod_") and f.endswith(".py")
        ]
        sol: dict[str, str] = {}
        for name in selected:
            src = starter[f"mod_{name}.py"]
            params: dict[str, Any] = {}
            if name == "rle":
                params["MAX_RUN"] = _extract_module_constant(src, "MAX_RUN")
            elif name == "intervals":
                params["GAP_TOLERANCE"] = _extract_module_constant(src, "GAP_TOLERANCE")
            elif name == "stream":
                params["CASE_FOLD"] = _extract_module_constant(src, "CASE_FOLD")
            elif name == "ratelimit":
                params["CAPACITY"] = _extract_module_constant(src, "CAPACITY")
                params["REFILL_PER_SEC"] = _extract_module_constant(src, "REFILL_PER_SEC")
            elif name == "schema":
                params["STRICT_EXTRA"] = _extract_module_constant(src, "STRICT_EXTRA")
            elif name == "rules":
                params["THRESHOLD"] = _extract_module_constant(src, "THRESHOLD")
            if difficulty >= 5:
                sol[f"mod_{name}.py"] = _r1_module_reference_d5(name, params)
            else:
                sol[f"mod_{name}.py"] = _r1_module_reference(name, params)
        sol["registry.py"] = _r1_registry_reference(selected)
        return sol
    if regime == "R2":
        max_tx = int(_extract_module_constant(starter["validator.py"], "MAX_TX_AMOUNT"))
        if difficulty >= 5:
            return _r2_files_d5(set(), max_tx)
        return _r2_files(set(), max_tx)
    if regime == "R3":
        threshold = int(_extract_module_constant(starter["resolver.py"], "THRESHOLD"))
        inclusive = bool(_extract_module_constant(starter["resolver.py"], "INCLUSIVE"))
        return _r3_files(set(), threshold, inclusive)
    raise ValueError(f"Unknown L-3 regime: {regime!r}")


def _generate_l3_code_bundle(
    regime: str,
    n_tasks: int = 8,
    seed: int = 42,
    difficulty: int = 3,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]]]:
    if regime not in REGIMES:
        raise ValueError(f"regime must be one of {REGIMES}, got {regime!r}")
    _require_positive_int(n_tasks, "n_tasks")
    _require_difficulty(difficulty)

    rng = _derive_rng(seed, "l3_code_tasks", regime, difficulty)
    tasks: list[dict[str, Any]] = []
    solutions: dict[str, dict[str, str]] = {}

    for idx in range(1, n_tasks + 1):
        task_id = f"L3-{regime}-{idx:03d}"
        if regime == "R1":
            n_domain = min(len(_L3_R1_DOMAIN_MODULES), max(3, difficulty + 2))
            selected = sorted(rng.sample(list(_L3_R1_DOMAIN_MODULES), n_domain))
            params_by_mod: dict[str, dict[str, Any]] = {}
            starter_files: dict[str, str] = {"contracts.py": _r1_contracts_source()}
            ref_solution: dict[str, str] = {}
            required_symbols: dict[str, list[str]] = {
                "contracts.py": ["ModuleResult", "validate_payload"],
                "registry.py": ["REGISTERED_MODULES", "run_pipeline"],
            }
            for name in selected:
                params: dict[str, Any] = {}
                if name == "rle":
                    params["MAX_RUN"] = rng.randint(3, 9)
                elif name == "intervals":
                    params["GAP_TOLERANCE"] = rng.randint(0, 2)
                elif name == "stream":
                    params["CASE_FOLD"] = bool(rng.getrandbits(1))
                elif name == "ratelimit":
                    params["CAPACITY"] = rng.randint(2, 5)
                    params["REFILL_PER_SEC"] = rng.choice([0.5, 1.0, 2.0])
                elif name == "schema":
                    params["STRICT_EXTRA"] = bool(rng.getrandbits(1))
                elif name == "rules":
                    params["THRESHOLD"] = rng.randint(5, 20)
                params_by_mod[name] = params
                fname = f"mod_{name}.py"
                if difficulty >= 5:
                    starter_files[fname] = _r1_module_starter_d5(name, params)
                    ref_solution[fname] = _r1_module_reference_d5(name, params)
                else:
                    starter_files[fname] = _r1_module_starter(name, params)
                    ref_solution[fname] = _r1_module_reference(name, params)
                required_symbols[fname] = ["process"]
            starter_files["registry.py"] = _r1_registry_starter(selected)
            ref_solution["registry.py"] = _r1_registry_reference(selected)
            required_files = [f"mod_{n}.py" for n in selected] + ["registry.py"]
            oracle_code = (
                _r1_oracle_tests_d5(selected, params_by_mod)
                if difficulty >= 5
                else _r1_oracle_tests(selected, params_by_mod)
            )
            prompt = (
                f"Implement the {len(selected)} disjoint domain modules ({', '.join(selected)}) "
                "and wire them into registry.py (REGISTERED_MODULES and run_pipeline). "
                "Respect the module-level configuration constants already defined in each starter file "
                "and return contracts.ModuleResult objects."
            )
            title = f"R1 Parallel Domain Pipeline ({len(selected)} modules)"
            hidden_edges: list[str] = []

        elif regime == "R2":
            n_bugs = min(len(_L3_R2_BUG_POOL), difficulty + 1)
            injected = set(rng.sample(list(_L3_R2_BUG_POOL), n_bugs))
            max_tx_amount = rng.randrange(200, 801, 50)
            initial_balance = max(max_tx_amount + 200, rng.randrange(600, 1501, 100))
            suffix = rng.randint(100, 999)
            accts = (f"acc_{suffix}_a", f"acc_{suffix}_b", f"acc_{suffix}_c")
            if difficulty >= 5:
                starter_files = _r2_files_d5(injected, max_tx_amount)
                ref_solution = _r2_files_d5(set(), max_tx_amount)
                oracle_code = _r2_oracle_tests_d5(max_tx_amount, initial_balance, accts)
                prompt = (
                    "The 5-file transactional ledger (models.py, ledger.py, validator.py, cache.py, engine.py) "
                    "exhibits intermittent accounting, fee-conservation, idempotency, caching, and batch-consistency "
                    "failures under load and invalid inputs. Audit the cross-module interactions against each module's "
                    "contract docstring and restore transactional correctness without breaking module symbols or interfaces. "
                    f"Configured max_tx_amount is {max_tx_amount}."
                )
            else:
                starter_files = _r2_files(injected, max_tx_amount)
                ref_solution = _r2_files(set(), max_tx_amount)
                oracle_code = _r2_oracle_tests(max_tx_amount, initial_balance, accts)
                prompt = (
                    "The 5-file transactional ledger (models.py, ledger.py, validator.py, cache.py, engine.py) "
                    "exhibits intermittent accounting, caching, and batch-consistency failures under load and invalid inputs. "
                    "Audit the cross-module interactions and restore transactional correctness without breaking module symbols "
                    f"or interfaces. Configured max_tx_amount is {max_tx_amount}."
                )
            required_files = ["models.py", "ledger.py", "validator.py", "engine.py", "cache.py"]
            required_symbols = {
                "models.py": ["Account", "Transaction"],
                "ledger.py": ["Ledger"],
                "validator.py": ["Validator"],
                "cache.py": ["BalanceCache"],
                "engine.py": ["TransactionEngine"],
            }
            title = f"R2 Coupled Ledger Repair ({n_bugs} injected defects)"
            hidden_edges = []

        else:  # R3
            k = min(4, max(2, difficulty))
            selected_edges = sorted(rng.sample(list(_L3_R3_EDGE_CASES), k))
            threshold = rng.randint(5, 25)
            inclusive = bool(rng.getrandbits(1))
            starter_files = _r3_files(set(selected_edges), threshold, inclusive)
            ref_solution = _r3_files(set(), threshold, inclusive)
            required_files = ["spec_types.py", "resolver.py", "pipeline.py"]
            required_symbols = {
                "spec_types.py": ["Record", "ResolutionResult"],
                "resolver.py": ["Resolver"],
                "pipeline.py": ["ResolutionPipeline"],
            }
            oracle_code = _r3_oracle_tests(selected_edges, threshold, inclusive)
            prompt = (
                "Audit and fix the 3-file record resolution pipeline (spec_types.py, resolver.py, pipeline.py). "
                "Watch for subtle interactions between null vs zero scores, deterministic tie-breaking, "
                f"inclusive={inclusive} threshold boundary semantics ({threshold}), versioned cache invalidation, "
                "duplicate record_id idempotency (highest version wins, then first seen), and atomic rollback on invalid negative scores."
            )
            title = f"R3 Adversarial Resolution Pipeline ({k} edge cases)"
            hidden_edges = selected_edges

        task_core: dict[str, Any] = {
            "task_id": task_id,
            "regime": regime,
            "regime_label": REGIME_LABELS[regime],
            "difficulty": difficulty,
            "title": title,
            "prompt": prompt,
            "starter_files": starter_files,
            "required_files": required_files,
            "required_symbols": required_symbols,
            "oracle_test_code": oracle_code,
            "hidden_edge_cases": hidden_edges,
        }
        task_core["task_sha256"] = _canonical_json_sha256(task_core)
        tasks.append(task_core)
        solutions[task_id] = ref_solution

    return tasks, solutions


def generate_l3_code_tasks(
    regime: str,
    n_tasks: int = 8,
    seed: int = 42,
    difficulty: int = 3,
) -> list[dict[str, Any]]:
    """Generate deterministic multi-file coding tasks with zero solution leakage."""
    tasks, _ = _generate_l3_code_bundle(regime, n_tasks=n_tasks, seed=seed, difficulty=difficulty)
    return tasks
