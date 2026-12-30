"""K3 baseline and reference improved solver source code constants."""
from __future__ import annotations

# ---------------------------------------------------------------------------
# §2.1 Reference Solvers (Genuine Non-Ceiling Headroom)
# ---------------------------------------------------------------------------

GEN0_BASELINE_SOLVER_SOURCE: str = '''
def solve(task):
    domain = task["domain"]
    if domain == "constrained_dag_scheduling":
        jobs = task["jobs"]
        job_map = {j["id"]: j for j in jobs}
        n_machines = task["n_machines"]
        res_cap = task["resource_capacity"]
        setup = task["setup_penalty"]

        rem = set(job_map.keys())
        done_end = {}
        mach_end = [0] * n_machines
        mach_fam = [None] * n_machines
        usage = {}
        schedule = []

        while rem:
            ready = [jid for jid in rem if all(p in done_end for p in job_map[jid]["predecessors"])]
            ready.sort()
            jid = ready[0]
            job = job_map[jid]
            dur = job["duration"]
            dem = job["demand"]
            fam = str(job["family"])

            best_m = 0
            best_s = None
            for m in range(n_machines):
                st = max(mach_end[m], max((done_end[p] for p in job["predecessors"]), default=0))
                if mach_fam[m] is not None:
                    st = max(st, mach_end[m] + setup[mach_fam[m]][fam])
                while any(usage.get(t, 0) + dem > res_cap for t in range(st, st + dur)):
                    st += 1
                if best_s is None or st < best_s:
                    best_s = st
                    best_m = m

            en = best_s + dur
            for t in range(best_s, en):
                usage[t] = usage.get(t, 0) + dem
            mach_end[best_m] = en
            mach_fam[best_m] = fam
            done_end[jid] = en
            rem.remove(jid)
            schedule.append({"job_id": jid, "machine": best_m, "start": best_s, "end": en})

        return {"schedule": schedule, "repair_steps": 0, "search_ops": ["greedy_construct"]}

    items = task["items"]
    n_bins = task["n_bins"]
    n_dims = task["n_dims"]
    caps = task["bin_capacities"]
    max_imb = task["max_load_imbalance"]
    conflicts = {}
    for u, v in task["conflicts"]:
        conflicts.setdefault(u, set()).add(v)
        conflicts.setdefault(v, set()).add(u)

    order = sorted(items, key=lambda it: it["value"] / max(1.0, float(sum(it["weights"]))), reverse=True)
    used = [[0] * n_dims for _ in range(n_bins)]
    bin_items = [set() for _ in range(n_bins)]
    assignments = {str(it["id"]): None for it in items}

    for it in order:
        iid = it["id"]
        ws = it["weights"]
        placed_b = None
        for b in range(n_bins):
            if any(other in conflicts.get(iid, ()) for other in bin_items[b]):
                continue
            if any(used[b][d] + ws[d] > caps[b][d] for d in range(n_dims)):
                continue
            loads = []
            for bb in range(n_bins):
                mx = 0.0
                for d in range(n_dims):
                    val = used[bb][d] + (ws[d] if bb == b else 0)
                    r = val / max(1.0, float(caps[bb][d]))
                    if r > mx:
                        mx = r
                loads.append(mx)
            if max(loads) - min(loads) <= max_imb + 1e-9:
                placed_b = b
                break
        if placed_b is not None:
            assignments[str(iid)] = placed_b
            bin_items[placed_b].add(iid)
            for d in range(n_dims):
                used[placed_b][d] += ws[d]

    return {"assignments": assignments, "repair_steps": 0, "search_ops": ["greedy_construct"]}
'''


REFERENCE_IMPROVED_SOLVER_SOURCE: str = '''
import math


def _compute_dag_priorities(jobs):
    job_map = {j["id"]: j for j in jobs}
    succs = {j["id"]: [] for j in jobs}
    for j in jobs:
        for p in j["predecessors"]:
            succs[p].append(j["id"])
    cp = {}

    def _cp(jid):
        if jid in cp:
            return cp[jid]
        j = job_map[jid]
        best = max((_cp(s) for s in succs[jid]), default=0)
        cp[jid] = j["duration"] + best
        return cp[jid]

    for jid in job_map:
        _cp(jid)
    return cp


def _decode_dag(job_map, order, n_machines, res_cap, setup, prefer_same_family=True):
    mach_jobs = [[] for _ in range(n_machines)]
    done_end = {}
    usage = {}
    placed = {}

    for jid in order:
        job = job_map[jid]
        dur = job["duration"]
        dem = job["demand"]
        fam = str(job["family"])
        est = max((done_end[p] for p in job["predecessors"]), default=0)

        best_choice = None
        for m in range(n_machines):
            lst = mach_jobs[m]
            for pos in range(len(lst) + 1):
                st = est
                prev_fam = None
                next_fam = None
                setup_in = 0
                setup_out = 0
                if pos > 0:
                    pj, ps, pe = lst[pos - 1]
                    prev_fam = str(job_map[pj]["family"])
                    setup_in = setup[prev_fam][fam]
                    if st < pe + setup_in:
                        st = pe + setup_in
                if pos < len(lst):
                    nj, ns, ne = lst[pos]
                    next_fam = str(job_map[nj]["family"])
                    setup_out = setup[fam][next_fam]
                    if st + dur + setup_out > ns:
                        continue
                while any(usage.get(t, 0) + dem > res_cap for t in range(st, st + dur)):
                    st += 1
                    if pos < len(lst):
                        nj, ns, ne = lst[pos]
                        if st + dur + setup_out > ns:
                            st = -1
                            break
                if st < 0:
                    continue
                en = st + dur
                tard = max(0, en - job["deadline"])
                delta_setup = setup_in + setup_out
                if prev_fam is not None and next_fam is not None:
                    delta_setup -= setup[prev_fam][next_fam]
                fam_bonus = 0.0 if (prefer_same_family and prev_fam == fam) else 0.35
                cost = (en, tard * 0.9 + delta_setup * 1.4 + fam_bonus, m, pos)
                if best_choice is None or cost < best_choice[0]:
                    best_choice = (cost, m, pos, st, en)

        _, bm, bpos, bst, ben = best_choice
        mach_jobs[bm].insert(bpos, (jid, bst, ben))
        for t in range(bst, ben):
            usage[t] = usage.get(t, 0) + dem
        done_end[jid] = ben
        placed[jid] = (bm, bst, ben)

    schedule = [{"job_id": jid, "machine": m, "start": s, "end": e} for jid, (m, s, e) in placed.items()]
    return schedule, placed, mach_jobs


def _score_dag(task, placed, mach_jobs):
    job_map = {j["id"]: j for j in task["jobs"]}
    setup = task["setup_penalty"]
    ref = max(1.0, float(task["reference_makespan_bound"]))
    makespan = max((e for _, _, e in placed.values()), default=0)
    tard = sum(max(0, placed[jid][2] - job_map[jid]["deadline"]) for jid in job_map)
    total_setup = 0
    for lst in mach_jobs:
        for i in range(1, len(lst)):
            pf = str(job_map[lst[i - 1][0]]["family"])
            cf = str(job_map[lst[i][0]]["family"])
            total_setup += setup[pf][cf]
    mr = min(1.0, ref / max(1.0, float(makespan)))
    tn = float(tard) / max(1.0, ref * 1.1)
    sn = float(total_setup) / max(1.0, float(len(job_map)) * 2.2)
    return 0.48 * mr + 0.30 * math.exp(-tn * 1.8) + 0.22 * math.exp(-sn * 1.5)


def _topo_sort(job_map, key_fn):
    indeg = {jid: len(j["predecessors"]) for jid, j in job_map.items()}
    succs = {jid: [] for jid in job_map}
    for jid, j in job_map.items():
        for p in j["predecessors"]:
            succs[p].append(jid)
    rem = set(job_map.keys())
    out = []
    while rem:
        ready = [jid for jid in rem if indeg[jid] == 0]
        ready.sort(key=key_fn)
        pick = ready[0]
        out.append(pick)
        rem.remove(pick)
        for s in succs[pick]:
            indeg[s] -= 1
    return out


def _solve_dag(task):
    jobs = task["jobs"]
    job_map = {j["id"]: j for j in jobs}
    n_machines = task["n_machines"]
    res_cap = task["resource_capacity"]
    setup = task["setup_penalty"]
    cp = _compute_dag_priorities(jobs)

    orders = [
        _topo_sort(job_map, lambda j: (-cp[j], job_map[j]["deadline"], job_map[j]["family"], j)),
        _topo_sort(job_map, lambda j: (job_map[j]["deadline"] - cp[j], -cp[j], j)),
        _topo_sort(job_map, lambda j: (job_map[j]["family"], -cp[j], job_map[j]["deadline"], j)),
        _topo_sort(job_map, lambda j: (-job_map[j]["duration"], job_map[j]["deadline"], j)),
    ]

    best_score = -1.0
    best_sched = None
    best_order = orders[0]
    repair_steps = 0

    for ord_idx, ord_list in enumerate(orders):
        sched, placed, mjobs = _decode_dag(
            job_map, ord_list, n_machines, res_cap, setup, prefer_same_family=(ord_idx != 1)
        )
        sc = _score_dag(task, placed, mjobs)
        if sc > best_score:
            best_score = sc
            best_sched = sched
            best_order = list(ord_list)

    # Local-search adjacent swap repair respecting precedence
    pos_map = {jid: i for i, jid in enumerate(best_order)}
    improved = True
    passes = 0
    while improved and passes < 3:
        improved = False
        passes += 1
        for i in range(len(best_order) - 1):
            a = best_order[i]
            b = best_order[i + 1]
            if a in job_map[b]["predecessors"]:
                continue
            cand = list(best_order)
            cand[i], cand[i + 1] = b, a
            sched, placed, mjobs = _decode_dag(job_map, cand, n_machines, res_cap, setup, True)
            sc = _score_dag(task, placed, mjobs)
            repair_steps += 1
            if sc > best_score + 1e-6:
                best_score = sc
                best_sched = sched
                best_order = cand
                improved = True

    return {
        "schedule": best_sched,
        "repair_steps": repair_steps,
        "search_ops": ["constructive", "lookahead", "local_search", "repair"],
    }


def _pack_eval(assign, item_map, n_bins, n_dims, caps, synergies, max_imb, ub_val):
    used = [[0] * n_dims for _ in range(n_bins)]
    val = 0.0
    for iid, b in assign.items():
        if b is not None:
            it = item_map[iid]
            val += it["value"]
            for d in range(n_dims):
                used[b][d] += it["weights"][d]
    syn = sum(bonus for u, v, bonus in synergies if assign[u] is not None and assign[u] == assign[v])
    loads = [max(used[b][d] / max(1.0, float(caps[b][d])) for d in range(n_dims)) for b in range(n_bins)]
    spread = max(loads) - min(loads) if loads else 0.0
    ok = spread <= max_imb + 1e-9
    sc = (val + syn) / ub_val - 0.08 * (spread / max(0.05, max_imb))
    return ok, sc, used, loads, spread


def _run_pack_order(order, item_map, conflicts, syn_map, n_bins, n_dims, caps, max_imb):
    used = [[0] * n_dims for _ in range(n_bins)]
    bin_items = [set() for _ in range(n_bins)]
    assign = {iid: None for iid in item_map}

    for iid in order:
        ws = item_map[iid]["weights"]
        best_b = None
        best_key = None
        for b in range(n_bins):
            if any(o in conflicts[iid] for o in bin_items[b]):
                continue
            if any(used[b][d] + ws[d] > caps[b][d] for d in range(n_dims)):
                continue
            syn_gain = sum(bonus for nb, bonus in syn_map[iid] if nb in bin_items[b])
            loads = []
            for bb in range(n_bins):
                mx = max(
                    (used[bb][d] + (ws[d] if bb == b else 0)) / max(1.0, float(caps[bb][d]))
                    for d in range(n_dims)
                )
                loads.append(mx)
            spread = max(loads) - min(loads)
            if spread > max_imb + 1e-9:
                continue
            key = (syn_gain - spread * 12.0 - max(loads) * 4.0)
            if best_key is None or key > best_key:
                best_key = key
                best_b = b
        if best_b is not None:
            assign[iid] = best_b
            bin_items[best_b].add(iid)
            for d in range(n_dims):
                used[best_b][d] += ws[d]
    return assign, used, bin_items


def _solve_packing(task):
    items = task["items"]
    item_map = {it["id"]: it for it in items}
    n_bins = task["n_bins"]
    n_dims = task["n_dims"]
    caps = task["bin_capacities"]
    synergies = [(u, v, float(b)) for u, v, b in task["synergies"]]
    max_imb = float(task["max_load_imbalance"])
    ub_val = max(1.0, float(task["upper_bound_value"]))

    conflicts = {it["id"]: set() for it in items}
    for u, v in task["conflicts"]:
        conflicts[u].add(v)
        conflicts[v].add(u)
    syn_map = {it["id"]: [] for it in items}
    syn_sum = {it["id"]: 0.0 for it in items}
    for u, v, bonus in synergies:
        syn_map[u].append((v, bonus))
        syn_map[v].append((u, bonus))
        syn_sum[u] += bonus
        syn_sum[v] += bonus

    def norm_w(it):
        return sum(it["weights"][d] / max(1.0, float(caps[0][d])) for d in range(n_dims))

    orders = [
        sorted(item_map.keys(), key=lambda i: (item_map[i]["value"] + 0.5 * syn_sum[i]) / max(0.01, norm_w(item_map[i])), reverse=True),
        sorted(item_map.keys(), key=lambda i: (len(conflicts[i]), item_map[i]["value"]), reverse=True),
        sorted(item_map.keys(), key=lambda i: (syn_sum[i], item_map[i]["value"]), reverse=True),
        sorted(item_map.keys(), key=lambda i: item_map[i]["value"], reverse=True),
    ]

    best_assign = {iid: None for iid in item_map}
    best_sc = -1e9
    repair_steps = 0

    for ord_list in orders:
        assign, used, bin_items = _run_pack_order(ord_list, item_map, conflicts, syn_map, n_bins, n_dims, caps, max_imb)
        # Local search: 1-item insert / move
        improved = True
        iters = 0
        while improved and iters < 4:
            improved = False
            iters += 1
            for iid in ord_list:
                curr_b = assign[iid]
                ws = item_map[iid]["weights"]
                _, cur_sc, _, _, _ = _pack_eval(assign, item_map, n_bins, n_dims, caps, synergies, max_imb, ub_val)
                best_move = None
                for b in range(n_bins):
                    if b == curr_b:
                        continue
                    if any(o in conflicts[iid] for o in bin_items[b]):
                        continue
                    if any(used[b][d] + ws[d] > caps[b][d] for d in range(n_dims)):
                        continue
                    assign[iid] = b
                    ok, sc, _, _, _ = _pack_eval(assign, item_map, n_bins, n_dims, caps, synergies, max_imb, ub_val)
                    assign[iid] = curr_b
                    repair_steps += 1
                    if ok and sc > cur_sc + 1e-6 and (best_move is None or sc > best_move[0]):
                        best_move = (sc, b)
                if best_move is not None:
                    _, nb = best_move
                    if curr_b is not None:
                        bin_items[curr_b].remove(iid)
                        for d in range(n_dims):
                            used[curr_b][d] -= ws[d]
                    assign[iid] = nb
                    bin_items[nb].add(iid)
                    for d in range(n_dims):
                        used[nb][d] += ws[d]
                    improved = True

        # Local search: 1-for-1 swap unpacked with packed
        unpacked = [i for i in ord_list if assign[i] is None]
        packed = [i for i in ord_list if assign[i] is not None]
        for ui in unpacked[:8]:
            uws = item_map[ui]["weights"]
            _, cur_sc, _, _, _ = _pack_eval(assign, item_map, n_bins, n_dims, caps, synergies, max_imb, ub_val)
            best_sw = None
            for pi in packed:
                pb = assign[pi]
                if pb is None:
                    continue
                if item_map[ui]["value"] + 0.3 * syn_sum[ui] <= item_map[pi]["value"] - 0.1 * syn_sum[pi]:
                    continue
                pws = item_map[pi]["weights"]
                if any(o in conflicts[ui] and o != pi for o in bin_items[pb]):
                    continue
                if any(used[pb][d] - pws[d] + uws[d] > caps[pb][d] for d in range(n_dims)):
                    continue
                assign[pi] = None
                assign[ui] = pb
                ok, sc, _, _, _ = _pack_eval(assign, item_map, n_bins, n_dims, caps, synergies, max_imb, ub_val)
                assign[ui] = None
                assign[pi] = pb
                repair_steps += 1
                if ok and sc > cur_sc + 1e-6 and (best_sw is None or sc > best_sw[0]):
                    best_sw = (sc, pi, pb)
            if best_sw is not None:
                _, pi, pb = best_sw
                pws = item_map[pi]["weights"]
                bin_items[pb].remove(pi)
                bin_items[pb].add(ui)
                for d in range(n_dims):
                    used[pb][d] = used[pb][d] - pws[d] + uws[d]
                assign[pi] = None
                assign[ui] = pb

        ok, sc, _, _, _ = _pack_eval(assign, item_map, n_bins, n_dims, caps, synergies, max_imb, ub_val)
        if ok and sc > best_sc:
            best_sc = sc
            best_assign = dict(assign)

    return {
        "assignments": {str(k): v for k, v in best_assign.items()},
        "repair_steps": max(1, repair_steps),
        "search_ops": ["constructive", "lookahead", "local_search", "repair"],
    }


def solve(task):
    if task["domain"] == "constrained_dag_scheduling":
        return _solve_dag(task)
    return _solve_packing(task)
'''

