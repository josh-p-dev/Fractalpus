// Each test runs against its own synthetic rows inside this process.
// The intentionally inadequate policies are negative controls.
use std::ffi::c_void;
type Handle = *mut c_void;
type Patch = [u8; 64 * 64 * 4];
const TOP: i32 = 304;
const SECOND: i32 = 489;
const WANTED: i32 = 901;
#[repr(C)]
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Probe {
    widget: i32,
    record: i32,
    revision: i32,
    enabled: i32,
}
extern "C" {
    fn apply_if_current(h: Handle, y: i32, record: i32, revision: i32) -> i32;
    fn lab_open() -> Handle;
    fn lab_close(h: Handle);
    fn layout(h: Handle, mode: i32);
    fn probe(h: Handle, y: i32) -> Probe;
    fn capture(h: Handle, y: i32, out: *mut u8) -> i32;
    fn issue_in_fixture(h: Handle, y: i32) -> i32;
}
// The only handle lives on the GUI thread. capture copies 64*64 RGBA bytes.
struct Lab(Handle);
impl Drop for Lab {
    fn drop(&mut self) {
        unsafe { lab_close(self.0) }
    }
}
impl Lab {
    fn set(&mut self, mode: i32) {
        unsafe { layout(self.0, mode) }
    }
    fn hit(&self, y: i32) -> Probe {
        unsafe { probe(self.0, y) }
    }
    fn patch(&self, y: i32) -> Patch {
        let mut out = [0; 64 * 64 * 4];
        assert_eq!(unsafe { capture(self.0, y, out.as_mut_ptr()) }, 1);
        // Exclude the trivial case of comparing two uniform background swatches.
        assert!(out.chunks_exact(4).any(|p| p != &out[..4]));
        out
    }
    fn click(&mut self, y: i32) -> i32 {
        unsafe { issue_in_fixture(self.0, y) }
    }
    fn replay(&mut self, mode: i32, name: &str, expected: [i32; 3]) {
        self.set(0);
        let before = self.hit(TOP);
        let p = self.patch(TOP);
        assert_eq!(before.record, WANTED);
        if mode != 0 {
            self.set(mode)
        }
        let now = self.hit(TOP);
        let changed = p
            .iter()
            .zip(self.patch(TOP))
            .filter(|(a, b)| **a != *b)
            .count();
        let same = changed == 0;
        assert_eq!(same, mode != 3);
        assert_eq!(before.widget == now.widget, mode != 1);
        assert_eq!(now.enabled, 1);
        assert_eq!(now.record, if mode == 1 || mode == 2 { 902 } else { 901 });
        // A click only records the build ID. It leaves the layout and binding intact.
        let pixel = if same { self.click(TOP) } else { 0 };
        let widget = if same && before.widget == now.widget {
            self.click(TOP)
        } else {
            0
        };
        let record = if same && before.record == now.record {
            self.click(TOP)
        } else {
            0
        };
        assert_eq!(record, if mode == 0 { 901 } else { 0 });
        let mutant = std::env::args().any(|arg| arg == "--mutate-widget-only");
        let valid = if mutant {
            before.widget == now.widget
        } else {
            before == now
        };
        let bound = if same && valid { self.click(TOP) } else { 0 };
        assert_eq!(
            [pixel, widget, bound],
            expected,
            "case {name} changed the wrong record or rejected a valid one"
        );
        // Retire the stale intent and look up the current bound record independently.
        let hits: Vec<_> = [TOP, SECOND]
            .into_iter()
            .filter(|&y| self.hit(y).record == WANTED)
            .collect();
        assert_eq!(hits.len(), 1);
        let y = hits[0];
        let fresh = self.hit(y);
        assert_eq!(fresh.enabled, 1);
        assert_eq!(fresh.record, WANTED);
        let replan = self.click(y);
        assert_eq!(replan, WANTED);
        println!(
            "{name},{changed},{},{},{pixel},{widget},{record},{bound},{y},{replan}",
            now.widget, now.record
        );
    }
}
fn main() {
    let mut lab = Lab(unsafe { lab_open() });
    assert!(!lab.0.is_null());
    println!("case,changed_patch_bytes,widget_now,record_now,patch_only,patch_plus_widget,patch_plus_record,original_with_binding_and_revision,fresh_y,fresh_effect");
    lab.replay(0, "unchanged", [901, 901, 901]);
    lab.replay(1, "moved_rows", [902, 0, 0]);
    lab.replay(2, "recycled_widgets", [902, 902, 0]);
    lab.replay(3, "repaint_only", [0, 0, 0]);
    // A fifth case demonstrates the boundary of the check. Full validation passes
    // on the original row. The fixture rebinds it before the synthetic input.
    lab.set(0);
    let plan = lab.hit(TOP);
    let p = lab.patch(TOP);
    assert_eq!(plan.record, WANTED);
    assert_eq!(plan, lab.hit(TOP));
    assert_eq!(p, lab.patch(TOP));
    lab.set(2);
    // A cooperative app can reject the stale request at its actual effect boundary.
    let rejected = unsafe { apply_if_current(lab.0, TOP, plan.record, plan.revision) };
    assert_eq!(rejected, 0);
    let current = lab.hit(SECOND);
    assert_eq!(current.record, WANTED);
    let applied = unsafe { apply_if_current(lab.0, SECOND, WANTED, current.revision) };
    assert_eq!(applied, WANTED);
    let effect = lab.click(TOP);
    assert_eq!(effect, 902);
    assert_eq!(p, lab.patch(TOP));
    eprintln!("post_check_rebind: validated B901, observed B{effect}. A fixture-side conditional operation rejected the stale plan and accepted the fresh one.");
}
