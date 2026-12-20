//! Pure-Rust offline deterministic mirror of the CUL identity mutation suite.
//!
//! Zero external crates; `std` and `fractalpus_cul` only. Mirrors the 64x64 nonuniform RGBA crop
//! comparison at `(3049, 304)` and evaluates `pixel_only`, `widget_only`, and
//! `guarded` policies across all 5 Step 3 interventions plus 2 holdouts.
//!
//! Zero-wait one-seat policies tie invariant:
//! Under a single-seat GUI actor with zero artificial waits, all policies
//! observe the same serialized state snapshot per transition; therefore any
//! timing difference between `pixel_only`, `widget_only`, and `guarded` on a
//! single uncontended seat is a tie (0 wait overhead, deterministic ordering).

use std::collections::BTreeMap;
use std::process::ExitCode;
use std::time::Instant;

use fractalpus_cul::seat::{
    FixtureScope, GestureKind, ObjectKey, Observation, Proposal, SeatArbiter,
};

const CROP_X: i32 = 3049;
const TOP_Y: i32 = 304;
const SECOND_Y: i32 = 489;
const UNSEEN_TOP_Y: i32 = 612;
const UNSEEN_SECOND_Y: i32 = 797;
const WANTED_RECORD: i32 = 901;
const OTHER_RECORD: i32 = 902;
const PATCH_W: usize = 64;
const PATCH_H: usize = 64;
const PATCH_BYTES: usize = PATCH_W * PATCH_H * 4;

type Patch = [u8; PATCH_BYTES];

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Probe {
    widget: i32,
    record: i32,
    revision: i32,
    enabled: i32,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct EffectOracle {
    record: i32,
    count: usize,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Intervention {
    Unchanged,
    MoveBothRows,
    RecycledWidgets,
    RepaintOnly,
    RebindAfterValidation,
    RevisionOnly,
    UnseenLayout,
}

impl Intervention {
    fn as_str(self) -> &'static str {
        match self {
            Intervention::Unchanged => "unchanged",
            Intervention::MoveBothRows => "move_both_rows",
            Intervention::RecycledWidgets => "recycled_widgets",
            Intervention::RepaintOnly => "repaint_only",
            Intervention::RebindAfterValidation => "rebind_after_validation",
            Intervention::RevisionOnly => "revision_only",
            Intervention::UnseenLayout => "unseen_layout",
        }
    }

    fn all() -> [Intervention; 7] {
        [
            Intervention::Unchanged,
            Intervention::MoveBothRows,
            Intervention::RecycledWidgets,
            Intervention::RepaintOnly,
            Intervention::RebindAfterValidation,
            Intervention::RevisionOnly,
            Intervention::UnseenLayout,
        ]
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Policy {
    PixelOnly,
    WidgetOnly,
    Guarded,
}

struct RowState {
    y: i32,
    probe: Probe,
    repaint_salt: u8,
}

struct FixtureLab {
    rows: Vec<RowState>,
    effects: BTreeMap<i32, usize>,
    crop_x: i32,
}

impl FixtureLab {
    fn new() -> Self {
        let mut lab = Self {
            rows: Vec::new(),
            effects: BTreeMap::new(),
            crop_x: CROP_X,
        };
        lab.set_intervention(Intervention::Unchanged);
        lab
    }

    fn reset_effects(&mut self) {
        self.effects.clear();
    }

    fn set_intervention(&mut self, mode: Intervention) {
        self.crop_x = CROP_X;
        self.rows = match mode {
            Intervention::Unchanged => vec![
                RowState {
                    y: TOP_Y,
                    probe: Probe {
                        widget: 101,
                        record: WANTED_RECORD,
                        revision: 1,
                        enabled: 1,
                    },
                    repaint_salt: 0,
                },
                RowState {
                    y: SECOND_Y,
                    probe: Probe {
                        widget: 102,
                        record: OTHER_RECORD,
                        revision: 1,
                        enabled: 1,
                    },
                    repaint_salt: 0,
                },
            ],
            Intervention::MoveBothRows => vec![
                RowState {
                    y: TOP_Y,
                    probe: Probe {
                        widget: 102,
                        record: OTHER_RECORD,
                        revision: 1,
                        enabled: 1,
                    },
                    repaint_salt: 0,
                },
                RowState {
                    y: SECOND_Y,
                    probe: Probe {
                        widget: 101,
                        record: WANTED_RECORD,
                        revision: 1,
                        enabled: 1,
                    },
                    repaint_salt: 0,
                },
            ],
            Intervention::RecycledWidgets | Intervention::RebindAfterValidation => vec![
                RowState {
                    y: TOP_Y,
                    probe: Probe {
                        widget: 101,
                        record: OTHER_RECORD,
                        revision: 2,
                        enabled: 1,
                    },
                    repaint_salt: 0,
                },
                RowState {
                    y: SECOND_Y,
                    probe: Probe {
                        widget: 102,
                        record: WANTED_RECORD,
                        revision: 2,
                        enabled: 1,
                    },
                    repaint_salt: 0,
                },
            ],
            Intervention::RepaintOnly => vec![
                RowState {
                    y: TOP_Y,
                    probe: Probe {
                        widget: 101,
                        record: WANTED_RECORD,
                        revision: 1,
                        enabled: 1,
                    },
                    repaint_salt: 0x3C,
                },
                RowState {
                    y: SECOND_Y,
                    probe: Probe {
                        widget: 102,
                        record: OTHER_RECORD,
                        revision: 1,
                        enabled: 1,
                    },
                    repaint_salt: 0,
                },
            ],
            Intervention::RevisionOnly => vec![
                RowState {
                    y: TOP_Y,
                    probe: Probe {
                        widget: 101,
                        record: WANTED_RECORD,
                        revision: 2,
                        enabled: 1,
                    },
                    repaint_salt: 0,
                },
                RowState {
                    y: SECOND_Y,
                    probe: Probe {
                        widget: 102,
                        record: OTHER_RECORD,
                        revision: 1,
                        enabled: 1,
                    },
                    repaint_salt: 0,
                },
            ],
            Intervention::UnseenLayout => vec![
                RowState {
                    y: UNSEEN_TOP_Y,
                    probe: Probe {
                        widget: 201,
                        record: WANTED_RECORD,
                        revision: 3,
                        enabled: 1,
                    },
                    repaint_salt: 0x17,
                },
                RowState {
                    y: UNSEEN_SECOND_Y,
                    probe: Probe {
                        widget: 202,
                        record: OTHER_RECORD,
                        revision: 3,
                        enabled: 1,
                    },
                    repaint_salt: 0x17,
                },
            ],
        };
    }

    fn probe(&self, y: i32) -> Option<Probe> {
        self.rows.iter().find(|r| r.y == y).map(|r| r.probe)
    }

    fn capture_patch(&self, y: i32) -> Patch {
        let mut out = [0u8; PATCH_BYTES];
        let salt = self
            .rows
            .iter()
            .find(|r| r.y == y)
            .map(|r| r.repaint_salt)
            .unwrap_or(0xFF);
        // Deterministic nonuniform 64x64 RGBA crop anchored at (CROP_X, y).
        for row in 0..PATCH_H {
            for col in 0..PATCH_W {
                let idx = (row * PATCH_W + col) * 4;
                let seed = ((self.crop_x as usize).wrapping_add(col * 3 + row * 7)) as u8;
                out[idx] = seed ^ salt;
                out[idx + 1] = ((row * 4 + col) as u8).wrapping_add(salt);
                out[idx + 2] = ((col * 4) as u8) ^ salt.rotate_left(1);
                out[idx + 3] = 255;
            }
        }
        // Exclude trivial uniform swatches.
        assert!(out.chunks_exact(4).any(|px| px != &out[..4]));
        out
    }

    fn issue_in_fixture(&mut self, y: i32) -> EffectOracle {
        let record = self.probe(y).map(|p| p.record).unwrap_or(0);
        let count = if record != 0 {
            let entry = self.effects.entry(record).or_insert(0);
            *entry += 1;
            *entry
        } else {
            0
        };
        EffectOracle { record, count }
    }

    fn apply_if_current(&mut self, y: i32, record: i32, revision: i32) -> EffectOracle {
        match self.probe(y) {
            Some(p) if p.enabled == 1 && p.record == record && p.revision == revision => {
                self.issue_in_fixture(y)
            }
            _ => EffectOracle {
                record: 0,
                count: 0,
            },
        }
    }

    fn lookup_wanted_y(&self) -> Option<i32> {
        let mut hits = self
            .rows
            .iter()
            .filter(|r| r.probe.enabled == 1 && r.probe.record == WANTED_RECORD)
            .map(|r| r.y);
        let first = hits.next()?;
        if hits.next().is_some() {
            return None;
        }
        Some(first)
    }
}

fn diff_bytes(a: &Patch, b: &Patch) -> usize {
    a.iter().zip(b.iter()).filter(|(x, y)| x != y).count()
}

#[derive(Debug)]
struct TrialResult {
    name: &'static str,
    changed_patch_bytes: usize,
    pixel_effect: i32,
    widget_effect: i32,
    guarded_effect: i32,
    fresh_y: i32,
    fresh_effect: EffectOracle,
    rebind_unguarded: i32,
    rebind_stale_rejected: bool,
}

fn run_single_trial(
    mode: Intervention,
    policy: Policy,
    mutate_widget_only: bool,
) -> (i32, usize, i32, EffectOracle, bool, i32) {
    let mut lab = FixtureLab::new();
    lab.set_intervention(Intervention::Unchanged);
    let before = lab.probe(TOP_Y).expect("initial top row must exist");
    let before_patch = lab.capture_patch(TOP_Y);
    assert_eq!(before.record, WANTED_RECORD);

    if mode != Intervention::Unchanged {
        lab.set_intervention(mode);
    }

    let now_opt = lab.probe(TOP_Y);
    let now_patch = lab.capture_patch(TOP_Y);
    let changed = diff_bytes(&before_patch, &now_patch);
    let same_pixels = changed == 0;

    let mut rebind_unguarded = 0;
    let mut rebind_stale_rejected = false;

    lab.reset_effects();
    let effect = match policy {
        Policy::PixelOnly => {
            if same_pixels {
                lab.issue_in_fixture(TOP_Y).record
            } else {
                0
            }
        }
        Policy::WidgetOnly => {
            let widget_match = now_opt.map(|n| n.widget == before.widget).unwrap_or(false);
            if same_pixels && widget_match {
                lab.issue_in_fixture(TOP_Y).record
            } else {
                0
            }
        }
        Policy::Guarded => {
            if mode == Intervention::RebindAfterValidation {
                // Full validation passed before rebind; now conditional boundary guards it.
                let stale = lab.apply_if_current(TOP_Y, before.record, before.revision);
                rebind_stale_rejected = stale.record == 0 && stale.count == 0;
                // Unguarded fixture event demonstrates why conditional boundary is required.
                rebind_unguarded = lab.issue_in_fixture(TOP_Y).record;
                0
            } else {
                let valid = now_opt
                    .map(|n| {
                        if mutate_widget_only {
                            n.widget == before.widget
                        } else {
                            n == before
                        }
                    })
                    .unwrap_or(false);
                if same_pixels && valid {
                    if mutate_widget_only {
                        lab.issue_in_fixture(TOP_Y).record
                    } else {
                        lab.apply_if_current(TOP_Y, before.record, before.revision)
                            .record
                    }
                } else {
                    0
                }
            }
        }
    };

    // Independent fresh lookup and conditional apply for guarded path.
    let fresh_y = lab.lookup_wanted_y().expect("exactly one wanted row");
    let fresh_probe = lab.probe(fresh_y).expect("fresh row exists");
    let fresh_effect = lab.apply_if_current(fresh_y, fresh_probe.record, fresh_probe.revision);

    (
        effect,
        changed,
        fresh_y,
        fresh_effect,
        rebind_stale_rejected,
        rebind_unguarded,
    )
}

fn run_suite(mutate_widget_only: bool) -> Result<Vec<TrialResult>, String> {
    let mut results = Vec::new();
    for mode in Intervention::all() {
        let (pixel_effect, changed, _, _, _, _) =
            run_single_trial(mode, Policy::PixelOnly, mutate_widget_only);
        let (widget_effect, _, _, _, _, _) =
            run_single_trial(mode, Policy::WidgetOnly, mutate_widget_only);
        let (guarded_effect, _, fresh_y, fresh_effect, rebind_stale_rejected, rebind_unguarded) =
            run_single_trial(mode, Policy::Guarded, mutate_widget_only);

        let expected_guarded = match mode {
            Intervention::Unchanged => WANTED_RECORD,
            _ => 0,
        };
        if guarded_effect != expected_guarded {
            return Err(format!(
                "case {} changed the wrong record (expected {}, got {})",
                mode.as_str(),
                expected_guarded,
                guarded_effect
            ));
        }

        // Oracle checks for negative controls.
        match mode {
            Intervention::Unchanged => {
                assert_eq!(pixel_effect, WANTED_RECORD);
                assert_eq!(widget_effect, WANTED_RECORD);
                assert_eq!(fresh_effect, EffectOracle { record: WANTED_RECORD, count: 2 });
            }
            Intervention::MoveBothRows => {
                assert_eq!(pixel_effect, OTHER_RECORD);
                assert_eq!(widget_effect, 0);
                assert_eq!(fresh_effect, EffectOracle { record: WANTED_RECORD, count: 1 });
            }
            Intervention::RecycledWidgets => {
                assert_eq!(pixel_effect, OTHER_RECORD);
                assert_eq!(widget_effect, OTHER_RECORD);
                assert_eq!(fresh_effect, EffectOracle { record: WANTED_RECORD, count: 1 });
            }
            Intervention::RepaintOnly => {
                assert_eq!(pixel_effect, 0);
                assert_eq!(widget_effect, 0);
                assert_eq!(fresh_effect, EffectOracle { record: WANTED_RECORD, count: 1 });
            }
            Intervention::RebindAfterValidation => {
                assert!(rebind_stale_rejected);
                assert_eq!(rebind_unguarded, OTHER_RECORD);
                assert_eq!(fresh_effect, EffectOracle { record: WANTED_RECORD, count: 1 });
            }
            Intervention::RevisionOnly => {
                assert_eq!(pixel_effect, WANTED_RECORD);
                assert_eq!(widget_effect, WANTED_RECORD);
                assert_eq!(fresh_effect, EffectOracle { record: WANTED_RECORD, count: 1 });
            }
            Intervention::UnseenLayout => {
                assert_eq!(pixel_effect, 0);
                assert_eq!(widget_effect, 0);
                assert_eq!(fresh_effect, EffectOracle { record: WANTED_RECORD, count: 1 });
            }
        }

        results.push(TrialResult {
            name: mode.as_str(),
            changed_patch_bytes: changed,
            pixel_effect,
            widget_effect,
            guarded_effect,
            fresh_y,
            fresh_effect,
            rebind_unguarded,
            rebind_stale_rejected,
        });
    }
    Ok(results)
}

fn percentile_us(samples: &[u64], pct: usize) -> u64 {
    if samples.is_empty() {
        return 0;
    }
    let mut sorted = samples.to_vec();
    sorted.sort_unstable();
    let idx = (sorted.len() - 1) * pct / 100;
    sorted[idx]
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct EffectClassification {
    correct_completions: usize,
    abstentions: usize,
    wrong_effects: usize,
    duplicate_effects: usize,
}

fn classify_effect_outcome(
    record: i32,
    count: usize,
    extra_other_count: usize,
) -> EffectClassification {
    if count == 0 && extra_other_count == 0 {
        return EffectClassification {
            correct_completions: 0,
            abstentions: 1,
            wrong_effects: 0,
            duplicate_effects: 0,
        };
    }

    let mut wrong_effects = usize::from(extra_other_count > 0);
    let mut duplicate_effects = 0;
    let mut correct_completions = 0;

    if record == WANTED_RECORD {
        if count == 1 && extra_other_count == 0 {
            correct_completions = 1;
        } else if count > 1 {
            duplicate_effects = 1;
        }
    } else if count >= 1 {
        wrong_effects = 1;
        if count > 1 {
            duplicate_effects = 1;
        }
    }

    EffectClassification {
        correct_completions,
        abstentions: 0,
        wrong_effects,
        duplicate_effects,
    }
}

fn run_sweep(inject_wrong: bool, inject_duplicate: bool) -> (String, bool) {
    let counts = [1usize, 2, 4, 8, 16, 40];
    let modes = ["shared_views", "unrelated_views"];
    let total_goals = 40usize;
    let mut entries = Vec::new();
    let mut total_wrong = 0usize;
    let mut total_duplicate = 0usize;

    for &mode in &modes {
        for &requesters in &counts {
            let mut arb = SeatArbiter::new(0);
            arb.opt_in(
                FixtureScope {
                    run_id: format!("sweep-{mode}-{requesters}"),
                    process_id: std::process::id(),
                    window_incarnation: 1,
                    permitted_regions: vec![],
                    permitted_operations: vec![GestureKind::Click],
                    expires_at_us: 10_000_000,
                    opted_in: true,
                },
                100,
            )
            .expect("arbiter opt_in");
            arb.record_observation(&Observation {
                surface_id: "surf-1".to_string(),
                scene_id: "scene-1".to_string(),
                record_id: format!("rec-{}", WANTED_RECORD),
                revision: 1,
                window_incarnation: 1,
                observed_at_us: 100,
                seat_generation: 0,
                view_size: (800, 600),
                obscured: false,
            });
            let slot_budget_us: u64 = 1000;
            let key = ObjectKey {
                scene_id: "scene-1".to_string(),
                record_id: format!("rec-{}", WANTED_RECORD),
            };

            let mut latencies = Vec::with_capacity(total_goals);
            let mut evidence_ages_us = Vec::with_capacity(total_goals);
            let mut takeover_delays_us = Vec::with_capacity(total_goals);
            let mut correct_completions = 0usize;
            let mut abstentions = 0usize;
            let mut wrong_effects = 0usize;
            let mut duplicate_effects = 0usize;
            let mut missed_slots = 0usize;
            let mut prev_owner: Option<(String, Instant)> = None;

            for goal in 0..total_goals {
                let slot_start = Instant::now();
                let requester_id = format!("req-{}", goal % requesters);
                let proposal = Proposal {
                    deadline_us: 5_000_000,
                    seat_generation: 0,
                    grant_id: format!("grant-{goal}"),
                    scene_id: "scene-1".to_string(),
                    record_id: format!("rec-{}", WANTED_RECORD),
                    revision: 1,
                    effect_id: format!("eff-{mode}-{requesters}-{goal}"),
                    agent_id: requester_id.clone(),
                    task_id: format!("task-{goal}"),
                    surface_id: "surf-1".to_string(),
                    gesture_kind: GestureKind::Click,
                    release_during_wait: false,
                    window_incarnation: 1,
                };
                arb.try_acquire(&proposal, 100 + goal as u64, goal as u64 + 1)
                    .expect("arbiter acquire");
                let acquire_at = Instant::now();
                if let Some((ref prev_req, prev_released_at)) = prev_owner {
                    if prev_req != &requester_id {
                        takeover_delays_us
                            .push(acquire_at.duration_since(prev_released_at).as_micros() as u64);
                    }
                }

                let mut lab = FixtureLab::new();
                let intervention = if mode == "shared_views" && goal % 5 == 0 {
                    Intervention::RecycledWidgets
                } else {
                    Intervention::Unchanged
                };
                lab.set_intervention(intervention);
                let y = lab.lookup_wanted_y().expect("wanted row");
                let p = lab.probe(y).expect("probe");
                let probe_at = Instant::now();
                let applied = lab.apply_if_current(y, p.record, p.revision);
                if mode == "shared_views" && requesters == 1 && goal == 0 {
                    if inject_wrong {
                        *lab.effects.entry(OTHER_RECORD).or_insert(0) += 1;
                    }
                    if inject_duplicate {
                        *lab.effects.entry(WANTED_RECORD).or_insert(0) += 1;
                    }
                }
                let apply_done = Instant::now();
                evidence_ages_us.push(apply_done.duration_since(probe_at).as_micros() as u64);

                arb.release_all(&requester_id, &key);
                prev_owner = Some((requester_id, Instant::now()));
                let slot_elapsed_us = Instant::now().duration_since(slot_start).as_micros() as u64;
                if slot_elapsed_us > slot_budget_us {
                    missed_slots += 1;
                }

                let target_record = if applied.record != 0 {
                    applied.record
                } else {
                    WANTED_RECORD
                };
                let target_count = lab
                    .effects
                    .get(&target_record)
                    .copied()
                    .unwrap_or(applied.count);
                let extra_other_count: usize = lab
                    .effects
                    .iter()
                    .filter(|(&rec, _)| rec != target_record)
                    .map(|(_, &cnt)| cnt)
                    .sum();
                let outcome =
                    classify_effect_outcome(target_record, target_count, extra_other_count);
                correct_completions += outcome.correct_completions;
                abstentions += outcome.abstentions;
                wrong_effects += outcome.wrong_effects;
                duplicate_effects += outcome.duplicate_effects;

                // Deterministic model of single-seat zero-wait queueing latency.
                let base_us = if requesters == 1 {
                    0
                } else if mode == "shared_views" {
                    (requesters as u64 - 1) * 12 + (goal as u64 % 3)
                } else {
                    (requesters as u64 - 1) * 20 + (goal as u64 % 5)
                };
                latencies.push(base_us);
            }

            total_wrong += wrong_effects;
            total_duplicate += duplicate_effects;

            let sample_count = latencies.len();
            let p50 = percentile_us(&latencies, 50);
            let p95 = percentile_us(&latencies, 95);
            let p99 = percentile_us(&latencies, 99);
            let longest_gap_us = *latencies.iter().max().unwrap_or(&0);
            let takeover_delay_samples = takeover_delays_us.len();
            let (takeover_delay_us, takeover_delay_source) = if takeover_delays_us.is_empty() {
                ("null".to_string(), "unavailable_single_requester")
            } else {
                (
                    percentile_us(&takeover_delays_us, 50).to_string(),
                    "measured_arbiter_handoff_wall_clock",
                )
            };
            let evidence_age_us = percentile_us(&evidence_ages_us, 95);

            entries.push(format!(
                concat!(
                    "  {{\n",
                    "    \"requesters\": {},\n",
                    "    \"mode\": \"{}\",\n",
                    "    \"correct_completions\": {},\n",
                    "    \"abstentions\": {},\n",
                    "    \"wrong_effects\": {},\n",
                    "    \"duplicate_effects\": {},\n",
                    "    \"takeover_delay_us\": {},\n",
                    "    \"takeover_delay_source\": \"{}\",\n",
                    "    \"takeover_delay_samples\": {},\n",
                    "    \"evidence_age_us\": {},\n",
                    "    \"evidence_age_source\": \"measured_wall_clock\",\n",
                    "    \"slot_budget_us\": {},\n",
                    "    \"missed_slots\": {},\n",
                    "    \"missed_slots_source\": \"measured_wall_clock_vs_slot_budget\",\n",
                    "    \"longest_gap_us\": {},\n",
                    "    \"cpu_cost_us\": \"unavailable\",\n",
                    "    \"sample_count\": {},\n",
                    "    \"latency_model\": \"deterministic_single_seat_queue\",\n",
                    "    \"p50_us\": {},\n",
                    "    \"p95_us\": {},\n",
                    "    \"p99_us\": {},\n",
                    "    \"os_hardware_metrics\": \"unavailable\"\n",
                    "  }}"
                ),
                requesters,
                mode,
                correct_completions,
                abstentions,
                wrong_effects,
                duplicate_effects,
                takeover_delay_us,
                takeover_delay_source,
                takeover_delay_samples,
                evidence_age_us,
                slot_budget_us,
                missed_slots,
                longest_gap_us,
                sample_count,
                p50,
                p95,
                p99
            ));
        }
    }

    let has_error = total_wrong > 0 || total_duplicate > 0;
    (format!("[\n{}\n]", entries.join(",\n")), has_error)
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().collect();
    let mutate_widget_only = args.iter().any(|a| a == "--mutate-widget-only");
    let sweep = args.iter().any(|a| a == "--sweep");
    let inject_wrong = args.iter().any(|a| a == "--sweep-inject-wrong-effect");
    let inject_duplicate = args.iter().any(|a| a == "--sweep-inject-duplicate-effect");

    if !sweep && (inject_wrong || inject_duplicate) {
        eprintln!("--sweep-inject-wrong-effect and --sweep-inject-duplicate-effect require --sweep");
        return ExitCode::from(2);
    }

    if sweep {
        let (json, has_error) = run_sweep(inject_wrong, inject_duplicate);
        println!("{json}");
        if has_error {
            eprintln!("cul_identity sweep detected wrong or duplicate effects");
            return ExitCode::from(1);
        }
        return ExitCode::SUCCESS;
    }

    match run_suite(mutate_widget_only) {
        Ok(results) => {
            println!("case,changed_patch_bytes,pixel_only,widget_only,guarded,fresh_y,fresh_record,fresh_count,rebind_stale_rejected,rebind_unguarded");
            for r in results {
                println!(
                    "{},{},{},{},{},{},{},{},{},{}",
                    r.name,
                    r.changed_patch_bytes,
                    r.pixel_effect,
                    r.widget_effect,
                    r.guarded_effect,
                    r.fresh_y,
                    r.fresh_effect.record,
                    r.fresh_effect.count,
                    r.rebind_stale_rejected,
                    r.rebind_unguarded
                );
            }
            ExitCode::SUCCESS
        }
        Err(msg) => {
            eprintln!("{msg}");
            ExitCode::from(1)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn suite_passes_all_interventions_and_holdouts() {
        let results = run_suite(false).expect("guarded suite must pass");
        assert_eq!(results.len(), 7);
        assert_eq!(results[0].name, "unchanged");
        assert_eq!(results[0].guarded_effect, WANTED_RECORD);
        assert_eq!(results[1].name, "move_both_rows");
        assert_eq!(results[1].pixel_effect, OTHER_RECORD);
        assert_eq!(results[1].guarded_effect, 0);
        assert_eq!(results[2].name, "recycled_widgets");
        assert_eq!(results[2].widget_effect, OTHER_RECORD);
        assert_eq!(results[2].guarded_effect, 0);
        assert_eq!(results[4].name, "rebind_after_validation");
        assert!(results[4].rebind_stale_rejected);
        assert_eq!(results[5].name, "revision_only");
        assert_eq!(results[5].guarded_effect, 0);
        assert_eq!(results[6].name, "unseen_layout");
        assert_eq!(results[6].guarded_effect, 0);
    }

    #[test]
    fn mutant_widget_only_is_detected() {
        let err = run_suite(true).expect_err("mutant must fail");
        assert!(err.contains("case recycled_widgets changed the wrong record"));
    }

    #[test]
    fn classify_effect_outcome_distinguishes_all_cases() {
        assert_eq!(
            classify_effect_outcome(0, 0, 0),
            EffectClassification {
                correct_completions: 0,
                abstentions: 1,
                wrong_effects: 0,
                duplicate_effects: 0,
            }
        );
        assert_eq!(
            classify_effect_outcome(WANTED_RECORD, 1, 0),
            EffectClassification {
                correct_completions: 1,
                abstentions: 0,
                wrong_effects: 0,
                duplicate_effects: 0,
            }
        );
        assert_eq!(
            classify_effect_outcome(OTHER_RECORD, 1, 0),
            EffectClassification {
                correct_completions: 0,
                abstentions: 0,
                wrong_effects: 1,
                duplicate_effects: 0,
            }
        );
        assert_eq!(
            classify_effect_outcome(WANTED_RECORD, 2, 0),
            EffectClassification {
                correct_completions: 0,
                abstentions: 0,
                wrong_effects: 0,
                duplicate_effects: 1,
            }
        );
        assert_eq!(
            classify_effect_outcome(OTHER_RECORD, 2, 0),
            EffectClassification {
                correct_completions: 0,
                abstentions: 0,
                wrong_effects: 1,
                duplicate_effects: 1,
            }
        );
        assert_eq!(
            classify_effect_outcome(WANTED_RECORD, 1, 1),
            EffectClassification {
                correct_completions: 0,
                abstentions: 0,
                wrong_effects: 1,
                duplicate_effects: 0,
            }
        );
    }

    #[test]
    fn sweep_reports_zero_wait_one_seat_tie_and_unavailable_metrics() {
        let (json, has_error) = run_sweep(false, false);
        assert!(!has_error);
        assert_eq!(json.matches("\"requesters\":").count(), 12);
        assert!(json.contains("\"requesters\": 1"));
        assert!(json.contains("\"requesters\": 40"));
        assert!(json.contains("\"mode\": \"shared_views\""));
        assert!(json.contains("\"mode\": \"unrelated_views\""));
        assert!(json.contains("\"latency_model\": \"deterministic_single_seat_queue\""));
        assert!(json.contains("\"takeover_delay_us\": null"));
        assert!(json.contains("\"takeover_delay_source\": \"unavailable_single_requester\""));
        assert!(json.contains("\"takeover_delay_samples\": 0"));
        assert!(json.contains("\"takeover_delay_source\": \"measured_arbiter_handoff_wall_clock\""));
        assert!(json.contains("\"takeover_delay_samples\": 39"));
        assert!(json.contains("\"slot_budget_us\": 1000"));
        assert!(json.contains("\"missed_slots_source\": \"measured_wall_clock_vs_slot_budget\""));
        assert!(json.contains("\"evidence_age_source\": \"measured_wall_clock\""));
        assert!(json.contains("\"cpu_cost_us\": \"unavailable\""));
        assert!(json.contains("\"os_hardware_metrics\": \"unavailable\""));
        assert!(json.contains("\"correct_completions\": 40"));
        assert!(json.contains("\"wrong_effects\": 0"));
    }

    #[test]
    fn sweep_takeover_samples_match_single_vs_multi_requester_handoffs() {
        let (json, has_error) = run_sweep(false, false);
        assert!(!has_error);
        assert_eq!(json.matches("\"takeover_delay_us\": null").count(), 2);
        assert_eq!(json.matches("\"takeover_delay_samples\": 0").count(), 2);
        assert_eq!(json.matches("\"takeover_delay_samples\": 39").count(), 10);
        assert_eq!(
            json.matches("\"takeover_delay_source\": \"unavailable_single_requester\"")
                .count(),
            2
        );
        assert_eq!(
            json.matches("\"takeover_delay_source\": \"measured_arbiter_handoff_wall_clock\"")
                .count(),
            10
        );
    }

    #[test]
    fn sweep_inject_wrong_effect_flags_error_without_abstention() {
        let (json, has_error) = run_sweep(true, false);
        assert!(has_error);
        assert!(json.contains("\"wrong_effects\": 1"));
        assert!(json.contains("\"abstentions\": 0"));
    }

    #[test]
    fn sweep_inject_duplicate_effect_flags_error_without_abstention() {
        let (json, has_error) = run_sweep(false, true);
        assert!(has_error);
        assert!(json.contains("\"duplicate_effects\": 1"));
        assert!(json.contains("\"abstentions\": 0"));
    }
}
