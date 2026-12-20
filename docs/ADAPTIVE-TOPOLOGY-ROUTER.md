# Adaptive Topology Router

`fractalpus.topology_router` provides a deterministic, research-grounded router that selects an execution topology for a task specification before dispatching agents.

## 1. Overview & Research Foundations

The router combines four complementary techniques:

1. **AdaptOrch (arXiv Feb 2026) — $O(|V| + |E|)$ Task DAG Shape Classification**
   - Classifies the task dependency graph into one of four structural shapes:
     - `parallel`: Independent subtasks with minimal cross-edges.
     - `sequential`: Linear or near-linear dependency chain.
     - `hierarchical`: Fan-out/fan-in or tree-structured delegation.
     - `hybrid`: Mixed parallel branches with sequential synchronization points.

2. **AgentConductor (July 2026) — Density-Aware Layered DAG Cost Penalty**
   - Computes a `density_penalty` term over the layered DAG to penalize unnecessary coordination overhead on small or tightly coupled tasks.
   - Prevents over-spawning multi-agent tiers when a single agent or flat peer guild is more cost-effective.

3. **Symphony-Coord (2026) — Online LinUCB Contextual Multi-Armed Bandit**
   - Uses an online Linear Upper Confidence Bound (`LinUCBBandit`) contextual bandit over the 4-dimensional feature vector:
     - `file_count`
     - `coupling_score`
     - `cognitive_depth`
     - `dependency_fanout`
   - Selects among four topology arms:
     - `single_agent`
     - `flat_peer_guild`
     - `2tier_lean`
     - `heterogeneous_4tier`

4. **Jev System-1 Router (`jev-1.16.0`) — Optional Live Feature Extraction with Deterministic Offline Fallback**
   - When `use_jev=True`, attempts live feature extraction via the Jev System-1 router.
   - If live extraction is unavailable or disabled, falls back deterministically to offline heuristics and records `jev_used=False` along with `fallback_reason`.

---

## 2. Public API Reference

### `TopologyDecision`

Dataclass representing the routing decision and its diagnostic metadata:

- `topology`: Selected topology arm (`single_agent` | `flat_peer_guild` | `2tier_lean` | `heterogeneous_4tier`).
- `dag_shape`: Classified DAG shape (`parallel` | `sequential` | `hierarchical` | `hybrid`).
- `density_penalty`: Computed AgentConductor density-aware cost penalty.
- `features`: Extracted context features (`file_count`, `coupling_score`, `cognitive_depth`, `dependency_fanout`).
- `jev_used`: Boolean indicating whether live Jev System-1 feature extraction was used.
- `fallback_reason`: String explaining why offline fallback was used (or `None` / empty when `jev_used=True`).
- `to_dict() -> dict`: Serializes the `TopologyDecision` instance into a JSON-compatible dictionary.

### `route_topology`

```python
route_topology(task_spec, *, bandit_state=None, use_jev=False) -> TopologyDecision
```

Routes a `task_spec` to a `TopologyDecision`:
- `task_spec`: Task specification dictionary or object describing files, dependencies, and complexity.
- `bandit_state`: Optional `LinUCBBandit` state (or path/dict) used for contextual arm selection.
- `use_jev`: When `True`, attempts live Jev System-1 feature extraction; defaults to `False` (deterministic offline mode).

### `LinUCBBandit` & `update_bandit`

- `LinUCBBandit`: Online LinUCB contextual multi-armed bandit maintaining per-arm ridge regression parameters over `(file_count, coupling_score, cognitive_depth, dependency_fanout)`.
- `update_bandit(bandit_state, task_spec, chosen_arm, reward, *, state_path=None)`:
  - Updates `bandit_state` with the observed `reward` for `chosen_arm` given `task_spec`.
  - Optionally persists the updated state to `state_path` when provided.

---

## 3. CLI Usage

Run the built-in self-test:

```bash
python -I -m fractalpus.topology_router --self-test
```

Route a task from JSON:

```bash
python -I -m fractalpus.topology_router --task-json '{"file_count": 4, "coupling_score": 0.3}'
```

Enable live Jev System-1 feature extraction and persist/load bandit state:

```bash
python -I -m fractalpus.topology_router --task-json '{"file_count": 12}' --use-jev --state-path .ops/bandit_state.json
```

### CLI Flags

- `--self-test`: Execute built-in verification checks and exit.
- `--task-json`: JSON string describing the task specification to route.
- `--use-jev`: Enable optional live Jev System-1 feature extraction (falls back deterministically if unavailable).
- `--state-path`: Path to load/save `LinUCBBandit` state.
