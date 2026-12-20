//! Hypothetical pointer scheduling. No input injection, desktop access or I/O
//! beyond argv and stdout. One nonpreemptible gesture per seat. Background
//! work continues while the seat is elsewhere. Four seats need four sessions.
use std::cmp::Reverse;
use std::collections::BinaryHeap;

const NAMES: [&str; 40] = [
    "CAD preview",
    "Mesh inspect",
    "Photo filter",
    "PDF thumbnails",
    "Color proof",
    "Texture view",
    "Font sample",
    "Vector trace",
    "Slide layout",
    "Layer panel",
    "Video proxies",
    "Audio peaks",
    "Mix preview",
    "Clip thumbnails",
    "EQ graph",
    "Beat grid",
    "Frame strip",
    "Wave zoom",
    "Track focus",
    "Marker list",
    "IDE index",
    "Test explorer",
    "Build report",
    "Query plan",
    "Profiler chart",
    "Diff viewer",
    "Symbol table",
    "Log filter",
    "Trace zoom",
    "Call tree",
    "Map terrain",
    "Data import",
    "Sheet recalc",
    "Chart series",
    "Pivot table",
    "Graph layout",
    "Archive list",
    "Local search",
    "Table sort",
    "Row details",
];
const WAIT: [u64; 10] = [2753, 1967, 1531, 1043, 811, 617, 403, 259, 149, 77];
const VERIFY: [u64; 10] = [137, 111, 89, 71, 57, 43, 123, 97, 63, 39];
const MODES: [&str; 4] = ["serial", "pipeline", "launch_all", "isolated"];

struct Job {
    id: usize,
    monitor: usize,
    wait: u64,
    verify: u64,
}

fn jobs(pct: u64) -> Vec<Job> {
    let scale = |ms: u64| (ms * pct).div_ceil(100);
    (0..40)
        .map(|i| Job {
            id: i + 1,
            monitor: 1 + i / 10,
            wait: scale(WAIT[i % 10]),
            verify: scale(VERIFY[(i + i / 10) % 10]),
        })
        .collect()
}

struct Action {
    job: usize,
    step: usize,
    monitor: usize,
    seat: usize,
    kind: &'static str,
    start: u64,
    end: u64,
    evidence: u64,
    from: (usize, usize),
    to: (usize, usize),
}

struct Run {
    mode: &'static str,
    seats: usize,
    peak: i32,
    tick: u64,
    travel: u64,
    elapsed: u64,
    busy: u64,
    actions: Vec<Action>,
    completions: Vec<(u64, usize)>, // (final evidence timestamp, job ID)
}

impl Run {
    fn utilization(&self) -> f64 {
        self.busy as f64 / (self.elapsed * self.seats as u64) as f64
    }
}

type Point = (usize, usize);

// Each display has two rows of five equally sized, nonoverlapping windows.
fn target(id: usize, step: usize) -> (&'static str, Point, Point) {
    let i = (id - 1) % 10;
    let (left, top) = (i % 5 * 768, i / 5 * 1080);
    if step == 1 {
        let p = (left + 205 + id * 47 % 322, top + 335 + id * 23 % 130);
        let kind = if matches!(i, 0 | 4 | 6) {
            "double_click"
        } else {
            "click"
        };
        (kind, p, p)
    } else if matches!(i, 1 | 5 | 7 | 8) {
        let y = top + 704 + id * 19 % 110;
        ("drag", (left + 145, y), (left + 593, y))
    } else {
        let p = (left + 309 + id * 31 % 304, top + 711 + id * 17 % 134);
        ("click", p, p)
    }
}

fn gesture(kind: &str) -> u64 {
    match kind {
        "click" => 19,
        "double_click" => 57,
        "drag" => 103,
        _ => unreachable!(),
    }
}

fn round_up(ms: u64, tick: u64) -> u64 {
    ms.div_ceil(tick) * tick
}

fn run(work: &[Job], mode: &'static str, tick: u64, travel_ms: u64) -> Run {
    let seats = if mode == "isolated" { 4 } else { 1 };
    let travel = round_up(travel_ms, tick);
    let mut actions = Vec::with_capacity(80);
    let mut completions = Vec::with_capacity(40);
    for seat in 1..=seats {
        let mut pending: Vec<_> = work
            .iter()
            .filter(|j| seats == 1 || j.monitor == seat)
            .collect();
        // Pop longest predicted wait first, lowest job ID breaks ties.
        pending.sort_by_key(|j| (j.wait, Reverse(j.id)));
        let mut signals: BinaryHeap<Reverse<(u64, usize)>> = BinaryHeap::new();
        let mut now = 0;
        while !pending.is_empty() || !signals.is_empty() {
            // Pipeline prioritizes ready follow-ups. Launch-all defers them
            // until all first gestures finish. Serial waits after every gesture.
            let follow = signals.peek().is_some_and(|&Reverse((at, _))| {
                pending.is_empty() || mode == "serial" || (mode != "launch_all" && at <= now)
            });
            let (j, step) = if follow {
                let Reverse((at, id)) = signals.pop().unwrap();
                now = now.max(at);
                (&work[id - 1], 2)
            } else {
                (pending.pop().unwrap(), 1)
            };
            let (kind, from, to) = target(j.id, step);
            let end = now + travel + round_up(gesture(kind), tick);
            let delay = if step == 1 { j.wait } else { j.verify };
            let evidence = end + round_up(delay, tick);
            actions.push(Action {
                job: j.id,
                step,
                monitor: j.monitor,
                seat,
                kind,
                start: now,
                end,
                evidence,
                from,
                to,
            });
            if step == 1 {
                signals.push(Reverse((evidence, j.id)));
            } else {
                completions.push((evidence, j.id));
            }
            now = if mode == "serial" { evidence } else { end };
        }
    }
    actions.sort_by_key(|a| (a.start, a.seat));
    completions.sort_unstable();
    let elapsed = completions.last().unwrap().0;
    let busy = actions.iter().map(|a| a.end - a.start).sum();
    // Half-open intervals. A completion at t leaves before a launch at t.
    let mut changes: Vec<_> = actions
        .iter()
        .filter(|a| a.step == 1)
        .map(|a| (a.start, 1))
        .collect();
    changes.extend(completions.iter().map(|&(t, _)| (t, -1)));
    changes.sort_unstable();
    let (mut live, mut peak) = (0, 0);
    for (_, delta) in changes {
        live += delta;
        peak = peak.max(live);
    }
    Run {
        mode,
        tick,
        seats,
        peak,
        travel,
        elapsed,
        busy,
        actions,
        completions,
    }
}

fn check(work: &[Job], runs: &[Run], travel_ms: u64) -> Vec<(&'static str, bool)> {
    let mut checks: Vec<(&'static str, bool)> = Vec::new();
    let mut test = |name: &'static str, ok: bool| {
        if let Some((_, pass)) = checks.iter_mut().find(|(k, _)| name == *k) {
            *pass &= ok;
        } else {
            checks.push((name, ok));
        }
    };
    test(
        "forty_jobs",
        work.len() == 40 && work.iter().enumerate().all(|(i, j)| j.id == i + 1),
    );
    test(
        "four_displays",
        (1..=4).all(|m| work.iter().filter(|j| j.monitor == m).count() == 10),
    );
    for r in runs {
        test(
            "same_work",
            r.actions.len() == 80
                && work.iter().all(|j| {
                    (1..=2).all(|s| {
                        r.actions
                            .iter()
                            .filter(|a| a.job == j.id && a.step == s)
                            .count()
                            == 1
                    })
                }),
        );
        test(
            "all_completed",
            r.completions.len() == 40
                && work
                    .iter()
                    .all(|j| r.completions.iter().filter(|(_, id)| *id == j.id).count() == 1),
        );
        test("bounded_utilization", r.busy > 0 && r.utilization() <= 1.0);
        test(
            "elapsed_includes_evidence",
            Some(r.elapsed) == r.actions.iter().map(|a| a.evidence).max(),
        );
        test(
            "in_flight",
            (1..=40).contains(&r.peak)
                && (r.mode != "serial" || r.peak == 1)
                && (r.mode != "launch_all" || r.peak == 40),
        );
        let mut free = [0; 5];
        let mut evidence = [[None; 3]; 41];
        let mut ready = 0;
        for a in &r.actions {
            let j = &work[a.job - 1];
            test("exclusive_input", a.start >= free[a.seat]);
            free[a.seat] = a.end;
            test(
                "valid_seat",
                a.monitor == j.monitor && a.seat == if r.seats == 4 { j.monitor } else { 1 },
            );
            if r.mode == "serial" {
                test("serial_waits", a.start >= ready);
                ready = a.evidence;
            }
            if a.step == 2 {
                test(
                    "dependency_order",
                    evidence[a.job][1].is_some_and(|at| a.start >= at),
                );
            }
            evidence[a.job][a.step] = Some(a.evidence);
            let delay = if a.step == 1 { j.wait } else { j.verify };
            test(
                "timing",
                a.start % r.tick == 0
                    && a.end == a.start + r.travel + round_up(gesture(a.kind), r.tick)
                    && a.evidence == a.end + round_up(delay, r.tick),
            );
            for (x, y) in [a.from, a.to] {
                test(
                    "target_in_window",
                    x < 3840 && y < 2160 && y / 1080 * 5 + x / 768 == (a.job - 1) % 10,
                );
            }
        }
        test(
            "completion_receipts",
            r.completions
                .iter()
                .all(|&(t, id)| evidence[id][2] == Some(t)),
        );
    }
    test(
        "equal_input_work",
        runs.chunks_exact(4)
            .all(|g| g.iter().all(|r| r.busy == g[0].busy)),
    );
    let zero = jobs(0);
    test(
        "no_wait_no_pipeline_gain",
        run(&zero, "serial", 1, travel_ms).elapsed == run(&zero, "pipeline", 1, travel_ms).elapsed,
    );
    checks
}

// JSON string fields come exclusively from fixed ASCII labels above.
// No user text is interpolated. Numeric arguments have already been parsed.
fn replay_json(work: &[Job], runs: &[Run], ticks: &[u64], travel: u64, pct: u64) {
    print!(
        r#"{{"assumptions":{{"synthetic":true,"monitors":4,"width":3840,"height":2160,"monitor_cols":2,"monitor_rows":2,"tile_cols":5,"tile_rows":2,"ticks_ms":[{}],"#,
        ticks
            .iter()
            .map(u64::to_string)
            .collect::<Vec<_>>()
            .join(",")
    );
    print!(
        r#""durations_ms":{{"travel":{travel},"click":19,"double_click":57,"drag":103}},"wait_pct":{pct},"#
    );
    print!(concat!(
        r#""clock":"Tick rounds travel, gesture and post-gesture evidence delays up separately.","#,
        r#""layout":"Row-major, 10 visible independent windows per screen, screen-local pixels.","#,
        r#""start":"Each pointer starts at (1920,1080) on its first screen.","#,
        r#""focus":"Direct travel includes focus acquisition with no penalty by distance.","#,
        r#""resource":"One held pointer per seat. Independent sessions only in isolated mode.","#,
        r#""evidence":"End releases the pointer. Evidence unlocks step 2 or confirms completion.","#,
        r#""omissions":"No observation errors, planner time, interruptions, dialogs, OS jitter or preemption."}},"jobs":["#
    ));
    for j in work {
        if j.id != 1 {
            print!(",");
        }
        print!(
            r#"{{"id":{},"monitor":{},"name":"{}","wait_ms":{},"verify_ms":{}}}"#,
            j.id,
            j.monitor,
            NAMES[j.id - 1],
            j.wait,
            j.verify
        );
    }
    print!(r#"],"runs":["#);
    for (i, r) in runs.iter().enumerate() {
        if i != 0 {
            print!(",");
        }
        let u = format!("{:.6}", r.utilization()).parse::<f64>().unwrap();
        print!(
            r#"{{"mode":"{}","tick_ms":{},"seats":{},"peak":{},"travel_ms":{},"elapsed_ms":{},"busy_ms":{},"utilization":{u:?},"actions":["#,
            r.mode, r.tick, r.seats, r.peak, r.travel, r.elapsed, r.busy
        );
        for (n, a) in r.actions.iter().enumerate() {
            if n != 0 {
                print!(",");
            }
            print!(
                r#"{{"job":{},"step":{},"monitor":{},"seat":{},"kind":"{}","start":{},"end":{},"evidence":{},"x":{},"y":{},"x2":{},"y2":{}}}"#,
                a.job,
                a.step,
                a.monitor,
                a.seat,
                a.kind,
                a.start,
                a.end,
                a.evidence,
                a.from.0,
                a.from.1,
                a.to.0,
                a.to.1
            );
        }
        print!(r#"],"completions":["#);
        for (n, (t, id)) in r.completions.iter().enumerate() {
            if n != 0 {
                print!(",");
            }
            print!(r#"{{"job":{id},"time":{t}}}"#);
        }
        print!("]}}");
    }
    print!("],");
}

fn number(s: Option<String>, minimum: u64) -> Result<u64, String> {
    // Bound products and cumulative time well below u64::MAX.
    s.and_then(|v| v.parse().ok())
        .filter(|n| (minimum..=u32::MAX as u64).contains(n))
        .ok_or_else(|| format!("Expected integer from {minimum} to {}", u32::MAX))
}

fn main() -> Result<(), String> {
    let mut args = std::env::args().skip(1).peekable();
    let mut ticks = vec![1, 8, 16];
    let (mut travel, mut pct) = (9, 100);
    let (mut json, mut tests) = (false, false);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--json" => json = true,
            "--self-test" => tests = true,
            "--wait-pct" => pct = number(args.next(), 0)?,
            "--travel-ms" => travel = number(args.next(), 1)?,
            "--ticks" => {
                ticks.clear();
                while args.peek().is_some_and(|s| !s.starts_with("--")) {
                    let tick = number(args.next(), 1)?;
                    if !ticks.contains(&tick) {
                        ticks.push(tick);
                    }
                }
                if ticks.is_empty() {
                    return Err("--ticks needs at least one period in ms".into());
                }
            }
            "-h" | "--help" => {
                println!("schedule [--ticks 1 8 16] [--travel-ms 9] [--wait-pct 100] [--json] [--self-test]");
                println!("Hypothetical desktop replay. Use --wait-pct 0 to remove all background delays.");
                return Ok(());
            }
            _ => return Err(format!("Unknown option {arg}")),
        }
    }
    let work = jobs(pct);
    let mut runs = Vec::new();
    for &tick in &ticks {
        for mode in MODES {
            runs.push(run(&work, mode, tick, travel));
        }
    }
    let checks = check(&work, &runs, travel);
    let passed = checks.iter().filter(|(_, ok)| *ok).count();
    if json {
        if tests {
            print!("{{");
        } else {
            replay_json(&work, &runs, &ticks, travel, pct);
        }
        let body = checks
            .iter()
            .map(|(k, v)| format!(r#""{k}":{v}"#))
            .collect::<Vec<_>>()
            .join(",");
        println!(r#""checks":{{{body}}}}}"#);
    } else if tests {
        for (name, ok) in &checks {
            println!("{} {name}", if *ok { "PASS" } else { "FAIL" });
        }
    } else {
        println!("40 synthetic native jobs | 4 displays | 80 gestures | hypothetical times");
        println!("No live measurements. Independent seats require isolated sessions.");
        println!("Tick    Mode       Seats   Elapsed   Seat-work  Occupancy   vs serial   Peak");
        for group in runs.chunks_exact(4) {
            for r in group {
                println!(
                    "{:3} ms  {:<10} {:4} {:8}ms {:8}ms {:8.1}% {:10.2}x {:7}",
                    r.tick,
                    r.mode,
                    r.seats,
                    r.elapsed,
                    r.busy,
                    r.utilization() * 100.,
                    group[0].elapsed as f64 / r.elapsed as f64,
                    r.peak
                );
            }
        }
        println!("Checks passed {passed}/{}", checks.len());
    }
    if passed != checks.len() {
        return Err("Schedule invariant failed".into());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn default_replay() {
        let work = jobs(100);
        for (tick, expected) in [
            (1, [45800, 4129, 4111, 2984]),
            (8, [47072, 5056, 5032, 3024]),
            (16, [47872, 5600, 5584, 3040]),
        ] {
            let runs = MODES.map(|m| run(&work, m, tick, 9));
            assert_eq!(runs.each_ref().map(|r| r.elapsed), expected);
            if tick == 1 {
                assert_eq!(runs.each_ref().map(|r| r.peak), [1, 36, 40, 40]);
            }
        }
    }

    #[test]
    fn no_wait_control() {
        let work = jobs(0);
        assert_eq!(
            MODES.map(|m| run(&work, m, 1, 9).elapsed),
            [4040, 4040, 4040, 1010]
        );
    }

    #[test]
    fn timing_and_exclusivity() {
        for pct in [0, 1, 100, 250] {
            let work = jobs(pct);
            for tick in [1, 4, 8, 16, 33] {
                let runs = MODES.map(|m| run(&work, m, tick, 12));
                let checks = check(&work, &runs, 12);
                assert_eq!(checks.len(), 16);
                for (name, ok) in checks {
                    assert!(ok, "{name} at {pct}% and {tick} ms");
                }
            }
        }
    }
}
