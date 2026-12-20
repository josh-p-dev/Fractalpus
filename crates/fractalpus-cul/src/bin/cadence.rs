//! Real Rust timing, synthetic data. No interaction with a desktop.
//! The 1 kHz schedule drops obsolete proposal samples. It never queues
//! catch-up bursts. Do not apply this drop policy to button edges or effects.
use fractalpus_cul::{fixture, Seat, COUNT};
use std::hint::{black_box, spin_loop};
use std::thread;
use std::time::{Duration, Instant};

const MS: u64 = 1_000_000;
const SECOND: u64 = 1_000_000_000;
const FULL: usize = 3840 * 2160 * 4 * 4;
const TILES: usize = 256 * 256 * 4 * 4;
const CASES: [&str; 4] = ["idle", "patches", "full_inline", "full_thread"];
fn ns(start: Instant) -> u64 {
    start.elapsed().as_nanos() as u64
}

fn wait(start: Instant, deadline: u64, spin_ns: u64) {
    let due = start + Duration::from_nanos(deadline);
    let left = due.saturating_duration_since(Instant::now()).as_nanos() as u64;
    if left > spin_ns {
        thread::sleep(Duration::from_nanos(left - spin_ns))
    }
    while Instant::now() < due {
        spin_loop()
    }
}
struct Pixels {
    src: Vec<u8>,
    dst: Vec<u8>,
    times: Vec<u64>,
    next: u64,
}
impl Pixels {
    fn new(bytes: usize, frames: usize) -> Self {
        let mut s = Self {
            src: vec![0x31; bytes],
            dst: vec![0x29; bytes],
            times: Vec::with_capacity(frames),
            next: 0,
        };
        s.dst.copy_from_slice(black_box(&s.src));
        black_box(&s.dst);
        s
    }
    fn update(&mut self, now: u64) {
        if now < self.next {
            return;
        }
        // Advance to the next frame deadline. Older inputs can be discarded.
        let f = ((now + 1) * 60 - 1) / SECOND + 1;
        self.next = f * SECOND / 60;
        let s = Instant::now();
        self.dst.copy_from_slice(black_box(&self.src));
        black_box(&self.dst);
        self.times.push(ns(s));
    }
}
#[derive(Default)]
struct Record {
    wake: Vec<u64>,
    choose: Vec<u64>,
    finish: Vec<u64>,
    copy: Vec<u64>,
    late: u64,
}
fn quantile_us(data: &[u64], p: usize) -> f64 {
    if data.is_empty() {
        return 0.;
    }
    let mut v = data.to_vec();
    v.sort_unstable();
    v[(v.len() * p).div_ceil(100) - 1] as f64 / 1e3
}
fn trial(case: &str, slots: u64, spin_ns: u64) -> Record {
    let frames = (slots * 60).div_ceil(1000) as usize;
    let mut pixels = match case {
        "full_thread" | "full_inline" => Some(Pixels::new(FULL, frames)),
        "patches" => Some(Pixels::new(TILES, frames)),
        "idle" => None,
        _ => unreachable!(),
    };
    let mut data = Record {
        wake: Vec::with_capacity(slots as usize),
        choose: Vec::with_capacity(slots as usize),
        finish: Vec::with_capacity(slots as usize),
        ..Record::default()
    };
    let mut work = fixture();
    let seat = Seat::default();
    let duration = slots * MS;
    let start = Instant::now() + Duration::from_millis(40);
    let helper = if case == "full_thread" {
        let mut p = pixels.take().unwrap();
        Some(thread::spawn(move || {
            loop {
                wait(start, p.next, 0);
                let t = ns(start);
                if t >= duration {
                    break;
                }
                p.update(t)
            }
            p.times
        }))
    } else {
        None
    };
    let mut next = 0;
    loop {
        let sample = if next < slots { next * MS } else { duration };
        let deadline = pixels.as_ref().map_or(sample, |p| p.next.min(sample));
        if deadline >= duration {
            break;
        }
        wait(start, deadline, spin_ns);
        let t = ns(start);
        if t >= duration {
            break;
        }
        if t >= sample {
            // Count one wake per 1 ms slot. A whole missed slot stays missed.
            let index = t / MS;
            next = index + 1;
            // Change one observation on every tick and rescore 40 proposals.
            let n = index as usize % COUNT;
            work[n].1.effect_busy = !work[n].1.effect_busy;
            let before = ns(start);
            black_box(black_box(&seat).choose(black_box(&work), black_box(t / 1000)));
            let end = ns(start);
            data.wake.push(t - index * MS);
            data.choose.push(end - before);
            data.finish.push(end - index * MS);
            if end >= next * MS {
                data.late += 1
            }
        }
        if let Some(p) = pixels.as_mut() {
            let t = ns(start);
            if t < duration {
                p.update(t)
            }
        }
    }
    data.copy = if let Some(h) = helper {
        h.join().unwrap()
    } else {
        pixels.map_or(vec![], |p| p.times)
    };
    assert!(data.wake.len() <= slots as usize && data.copy.len() <= frames);
    data
}

fn main() {
    let args: Vec<_> = std::env::args().skip(1).collect();
    if args.iter().any(|s| s == "--help") {
        println!("cadence [rounds=3] [slots=2000] [spin_tail_us=0]\n1000 slots per second. About 260 MiB peak buffer payload. No desktop access.");
        return;
    }
    let number = |i: usize, d: u64| {
        args.get(i)
            .map_or(d, |s| s.parse::<u64>().expect("expected unsigned number"))
    };
    let (rounds, slots, tail) = (number(0, 3), number(1, 2000), number(2, 0));
    assert!((1..=20).contains(&rounds) && (200..=30000).contains(&slots) && tail <= 250);
    println!("case,round,spin_us,slots,served,missed,late_finish,hit_pct,wake_p50_us,wake_p99_us,choose_p50_us,choose_p99_us,finish_p99_us,copies,copy_p50_us");
    for r in 0..rounds {
        for i in 0..4 {
            let case = CASES[(i + r as usize) % 4];
            let d = trial(case, slots, tail * 1000);
            let hit = d.wake.len() as u64;
            println!(
                "{case},{},{tail},{slots},{hit},{},{},{:.3},{:.3},{:.3},{:.3},{:.3},{:.3},{},{:.3}",
                r + 1,
                slots - hit,
                d.late,
                100. * hit as f64 / slots as f64,
                quantile_us(&d.wake, 50),
                quantile_us(&d.wake, 99),
                quantile_us(&d.choose, 50),
                quantile_us(&d.choose, 99),
                quantile_us(&d.finish, 99),
                d.copy.len(),
                quantile_us(&d.copy, 50)
            );
        }
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn no_catchup() {
        let mut p = Pixels::new(1, 5);
        p.update(0);
        p.update(0);
        assert_eq!(p.times.len(), 1);
        p.update(54 * MS);
        assert_eq!(p.times.len(), 2);
        assert_eq!(p.next, 4 * SECOND / 60);
    }
    #[test]
    fn percentile() {
        assert_eq!(quantile_us(&[3000, 1000, 2000], 50), 2.);
    }
}
