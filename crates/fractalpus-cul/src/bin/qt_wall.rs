//! A synthetic, app-local Qt trial. Compile with --features qt --bin native.
//! Only the bridge knows Qt. This binary owns scheduling and validation.
use std::ffi::{c_char, c_void, CStr};
use std::time::Instant;

type Handle = *mut c_void;
#[repr(C)]
#[derive(Clone, Copy)]
struct Point {
    x: i32,
    y: i32,
}
#[repr(C)]
#[derive(Clone, Copy)]
struct Frame {
    xywh: [i32; 4],
    digest: u64,
}
#[repr(C)]
struct State {
    target: i32,
    checked: i32,
    clicks: i32,
    last: i32,
    edits: i32,
}
extern "C" {
    fn cul_open() -> Handle;
    fn cul_close(h: Handle);
    fn cul_version() -> *const c_char;
    fn cul_locate(h: Handle, window: i32, id: i32) -> Point;
    fn cul_state(h: Handle, window: i32, p: Point) -> State;
    fn cul_click(h: Handle, window: i32, p: Point);
    fn cul_swap(h: Handle);
    fn cul_operator(h: Handle) -> i32;
    fn cul_updates(h: Handle, enabled: i32);
    fn cul_frame(h: Handle, window: i32) -> Frame;
}

#[derive(Clone, Copy)]
struct Intent {
    window: i32,
    id: i32,
    p: Point,
    epoch: i32,
}
#[derive(PartialEq, Debug)]
enum Result {
    Reviewed,
    Yield,
    Expired,
    Stale,
    Duplicate,
}

// SAFETY: h is owned by this non-Send Rust value on the GUI thread. The four
// window indices come only from bounded loops, and no Qt pointers escape.
struct Desk {
    h: Handle,
    epoch: i32,
    paused: bool,
}
impl Drop for Desk {
    fn drop(&mut self) {
        unsafe { cul_close(self.h) };
    }
}
impl Desk {
    fn plan(&self, window: i32, id: i32) -> Intent {
        let p = unsafe { cul_locate(self.h, window, id) };
        assert!(p.x >= 0 && p.y >= 0);
        Intent {
            window,
            id,
            p,
            epoch: self.epoch,
        }
    }
    fn state(&self, task: Intent) -> State {
        unsafe { cul_state(self.h, task.window, task.p) }
    }
    fn commit(&mut self, task: Intent) -> Result {
        let s = self.state(task);
        if s.edits != self.epoch {
            self.epoch = s.edits;
            self.paused = true;
        }
        if self.paused {
            return Result::Yield;
        }
        if task.epoch != self.epoch {
            return Result::Expired;
        }
        if s.target != task.id {
            return Result::Stale;
        }
        if s.checked != 0 {
            return Result::Duplicate;
        }
        // No event-loop pump between validation and app-local dispatch.
        unsafe { cul_click(self.h, task.window, task.p) };
        let after = self.state(task);
        assert_eq!(
            (after.target, after.checked, after.last, after.clicks),
            (task.id, 1, task.id, s.clicks + 1)
        );
        Result::Reviewed
    }
    fn measure(&mut self, task: Intent, samples: &mut Vec<u128>) {
        let start = Instant::now();
        let result = self.commit(task);
        let nanos = start.elapsed().as_nanos();
        assert_eq!(result, Result::Reviewed);
        samples.push(nanos);
    }
    fn frames(&self) -> [Frame; 4] {
        std::array::from_fn(|index| {
            let i = index as i32;
            let image = unsafe { cul_frame(self.h, i) };
            assert_eq!(image.xywh, [(i % 2 - 1) * 3840, i / 2 * 2160, 3840, 2160]);
            image
        })
    }
}

fn main() {
    let defer_paint = match std::env::args().skip(1).collect::<Vec<_>>().as_slice() {
        [] => false,
        [arg] if arg == "--defer-paint" => true,
        [arg] if arg == "--help" || arg == "-h" => {
            println!("native [--defer-paint]\nRun 40 synthetic in-process Qt tasks. Optionally batch widget repaints until after dispatch.");
            return;
        }
        _ => panic!("Usage: native [--defer-paint]"),
    };
    let mut desk = Desk {
        h: unsafe { cul_open() },
        epoch: 0,
        paused: false,
    };
    assert!(!desk.h.is_null());
    let version = unsafe { CStr::from_ptr(cul_version()) }.to_str().unwrap();
    // Interleave ten tasks from each window. All events execute serially.
    let mut todo = Vec::with_capacity(40);
    for row in 0..10 {
        for w in 0..4 {
            todo.push(desk.plan(w, 901 + 10 * w + row));
        }
    }
    let mut timings = Vec::with_capacity(todo.len());
    let before = desk.frames();
    let old = todo[0];
    unsafe { cul_swap(desk.h) };
    let wrong = desk.state(old).target;
    assert_eq!(wrong, 902);
    assert_eq!(desk.commit(old), Result::Stale);
    assert_eq!(desk.state(old).clicks, 0);
    let fresh = desk.plan(old.window, old.id);
    let batch = Instant::now();
    if defer_paint {
        unsafe { cul_updates(desk.h, 0) };
    }
    desk.measure(fresh, &mut timings);
    assert_eq!(desk.commit(fresh), Result::Duplicate);
    assert_eq!(desk.state(fresh).clicks, 1);

    // A key edit in the first window pauses dispatch in the second.
    assert_eq!(unsafe { cul_operator(desk.h) }, 1);
    assert_eq!(desk.commit(todo[1]), Result::Yield);
    desk.paused = false; // Explicit simulated operator resume.
    assert_eq!(desk.commit(todo[1]), Result::Expired);
    assert_eq!(desk.state(fresh).clicks, 1);
    for task in &todo[1..] {
        let current = desk.plan(task.window, task.id);
        desk.measure(current, &mut timings);
    }
    // Measure the whole batch too, including any redraw deferred by the fixture.
    let flush = Instant::now();
    unsafe { cul_updates(desk.h, 1) };
    let flush_ns = flush.elapsed().as_nanos();
    let batch_ns = batch.elapsed().as_nanos();

    let after = desk.frames();
    let mut checked = [0; 4];
    for task in &todo {
        let observed = desk.state(desk.plan(task.window, task.id));
        assert_eq!((observed.target, observed.checked), (task.id, 1));
        checked[task.window as usize] += 1;
    }
    assert_eq!(checked, [10; 4]);
    let clicks = desk.state(fresh).clicks;
    assert_eq!(clicks, 40);
    for i in 0..4 {
        assert_ne!(before[i].digest, after[i].digest);
        assert!(before[..i]
            .iter()
            .all(|frame| frame.digest != before[i].digest));
    }
    timings.sort_unstable();
    let digests = |frames: [Frame; 4]| frames.map(|f| format!("{:016x}", f.digest));
    let geom = before.map(|f| f.xywh);
    let (first, last) = (digests(before), digests(after));
    println!(
        r#"{{
  "fixture":"synthetic Qt widgets, serial in-process event dispatch",
  "qt":"{version}","platform":"offscreen",
  "windows_xywh":{geom:?},
  "widget_grabs":{{"before_sha256_prefix":{first:?},"after_sha256_prefix":{last:?}}},
  "stale":{{"planned":"B901","old_xy":[{},{}],"now_hits":"B{wrong}","blocked_clicks_emitted":0,"fresh_xy":[{},{}],"reviewed":"B901"}},
  "duplicate_retry":"suppressed",
  "operator":{{"simulated_input":"x","paused_other_window":true,"expired_plan_rejected_after_resume":true,"blocked_clicks_emitted":0}},
  "tasks":40,"clicked_signals":{clicks},"unique_reviewed":40,"checked_per_window":{checked:?},
  "defer_paint":{defer_paint},"final_event_pump_ns":{flush_ns},"batch_including_pump_ns":{batch_ns},
  "commit_ns":{{"scope":"in-process hit test, guards, Qt sendEvent and state verification. Excludes planning, final event pump, grabs and OS input.","n":40,"p50":{},"p95":{},"max":{}}}
}}"#,
        old.p.x, old.p.y, fresh.p.x, fresh.p.y, timings[19], timings[37], timings[39]
    );
}
