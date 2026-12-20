//! Reuse candidate extraction across independent task queries. All 16 x 16
//! input crops are synthetic and already aligned. No screen search, Jev,
//! resizing or rendering costs here. This test concerns amortization only.
use std::{hint::black_box, time::Instant};
const N: usize = 128;
const Q: usize = 40;
type Crop = [u8; 256];
type Mask = [u64; 4];
type Scene = [Crop; N];
fn sample(seed: u64) -> Crop {
    let mut state = seed + 1;
    std::array::from_fn(|_| {
        state = state
            .wrapping_mul(6364136223846793005)
            .wrapping_add(1442695040888963407);
        (state >> 56) as u8
    })
}
#[inline(never)]
fn describe(crop: &Crop) -> Mask {
    let mean = crop.iter().map(|&p| p as u32).sum::<u32>() / 256;
    std::array::from_fn(|n| {
        let mut bits = 0u64;
        for i in 0..64 {
            bits |= (((crop[n * 64 + i] as u32) > mean) as u64) << i;
        }
        bits
    })
}
fn distance(a: Mask, b: Mask) -> u32 {
    (0..4).map(|i| (a[i] ^ b[i]).count_ones()).sum()
}
#[derive(Default, Copy, Clone, Debug, Eq, PartialEq)]
enum Found {
    #[default]
    NoMatch,
    Ambiguous,
    Candidate(usize),
}
fn search(bank: &[Mask; N], query: Mask) -> Found {
    let (mut best, mut second, mut index) = (u32::MAX, u32::MAX, 0);
    for (i, &mask) in bank.iter().enumerate() {
        let d = distance(mask, query);
        if d < best {
            second = best;
            best = d;
            index = i
        } else {
            second = second.min(d)
        }
    }
    // Toy fixture thresholds only.
    if best > 16 {
        Found::NoMatch
    } else if second - best < 8 {
        Found::Ambiguous
    } else {
        Found::Candidate(index)
    }
}
fn features(scene: &Scene) -> [Mask; N] {
    std::array::from_fn(|n| describe(&scene[n]))
}
fn bench(mode: &str) -> Vec<u128> {
    let base: Scene = std::array::from_fn(|n| sample(n as u64));
    let queries: [Mask; Q] = std::array::from_fn(|n| describe(&base[n * 3]));
    let mut cache = features(&base);
    let mut times = Vec::with_capacity(200);
    for i in 0..220 {
        let mut scene = base;
        // Simulate 4 always-known dirty regions outside the reference set.
        for n in 124..128 {
            scene[n] = sample(1000 + i * 4 + n as u64)
        }
        let s = Instant::now();
        let mut result = [Found::NoMatch; Q];
        let crops = black_box(&scene);
        if mode == "private" {
            for (n, &query) in queries.iter().enumerate() {
                let local = features(black_box(crops));
                result[n] = search(&local, query);
            }
        } else {
            if mode == "dirty4" {
                for n in 124..128 {
                    cache[n] = describe(&crops[n])
                }
            } else {
                cache = features(crops)
            }
            for (n, &query) in queries.iter().enumerate() {
                result[n] = search(&cache, query)
            }
        }
        black_box(&result);
        let duration = s.elapsed().as_nanos();
        for (n, r) in result.iter().enumerate() {
            assert_eq!(*r, Found::Candidate(n * 3))
        }
        if i >= 20 {
            times.push(duration)
        }
    }
    times.sort_unstable();
    times
}
fn main() {
    println!("mode,queries,crops,features_rebuilt,rounds,p50_us,p99_us");
    for (mode, count) in [("private", N * Q), ("shared", N), ("dirty4", 4)] {
        let t = bench(mode);
        println!(
            "{mode},{Q},{N},{count},200,{:.3},{:.3}",
            t[99] as f64 / 1e3,
            t[197] as f64 / 1e3
        )
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn reject_tie_and_absence() {
        let mut scene: Scene = std::array::from_fn(|n| sample(n as u64));
        let q = describe(&scene[3]);
        assert_eq!(search(&features(&scene), q), Found::Candidate(3));
        assert_eq!(
            search(&features(&scene), describe(&sample(800))),
            Found::NoMatch
        );
        scene[2] = scene[3];
        assert_eq!(search(&features(&scene), q), Found::Ambiguous)
    }
    #[test]
    fn dirty_can_create_ambiguity() {
        let mut scene: Scene = std::array::from_fn(|n| sample(n as u64));
        let mut cached = features(&scene);
        let q = cached[3];
        scene[127] = scene[3];
        cached[127] = describe(&scene[127]);
        assert_eq!(cached, features(&scene));
        assert_eq!(search(&cached, q), Found::Ambiguous)
    }
}
