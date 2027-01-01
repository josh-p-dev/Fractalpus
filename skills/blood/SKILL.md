---
name: blood
description: Write, test and ship Blood code, or work on the Blood compiler. Use when a task touches `.blood` files, a `package.blood` or `workspace.blood`, a Blood store directory, `@derive`, the compiler under `compiler/`, or a Blood diagnostic that needs decoding. (Fractalpus)
disable-slash-command: true
---

# `[blood](slashCommand;blood)` — Unified 20-Crate Native Blood S0 Substrate

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

Store-backed `.blood` language (`v0.0.23`, store in user cache; always pass `--db DIR` / `$BLOOD_DB`). Verdicts auto-sync disk edits on the default branch unless `--frozen`.

- **Inner loop:** edit, run `blood --db <iso> test` (checks selected tests & what they reach; may skip untested `main()`).
- **Finish gate (once at end):** `blood --db <iso> check` + `blood --db <iso> lint` (0 findings) + `blood --db <iso> build --release` + `blood cache prune`.
- **Compiler/repo work:** see `AGENTS.md`, `pcp/roles/blood_worker.md`, `docs/compiler-workflow.md`, `docs/style.md`, `docs/invariants.md`.

> **Pre-alpha:** No back-compat before 1.0. Crypto (`std.crypto`, `std.hash` BLAKE3, `pkg/bls`, `pkg/jwt`, `pkg/kzg`, `pkg/merkle`, `pkg/secp256k1`) and TLS (`pkg/tls`, `pkg/tls/io`, `pkg/http/tls`) are unaudited — **not for production**.

## Upstream MIT Attribution

Vendored from [`anomalyco/blood`](https://github.com/anomalyco/blood) **`v0.0.23`**, commit **`f7deca4`**, under the **MIT License** (`Copyright (c) 2026 Anomaly`). See [`skills/blood/LICENSE.MIT`](LICENSE.MIT) for the verbatim license text and provenance notice. All 16 `.blood` examples and 3 `references/*.md` files are preserved byte-for-byte; the generated `guide-std` block below is verbatim upstream.

## Unified 20-Crate `fractalpus-native` Blood S0 Architecture

`fractalpus-native/workspace.blood` compiles the organism's `<5ms` deterministic S0 hot-path into a single SHA-256-verified `fractalpus-native` binary spanning 20 crates (plus nested sub-packages):
`sys_ffi`, `cli`, `kernel`, `hooks`, `bus_comms`, `autopilot`, `smartscripts` (`packs`, `miner`, `verify_proofs`), `architect`, `memory` (`verify`), `mcp` (`federation`), `oracle_rsi`, `board_ship` (`lease`, `disjoint`, `browser_mcp`), `octopus_brain`, `quality_gates`, `wire_mesh`, `humanizer`, `podcast`, and `intel`.

### Cross-Organism S0 / S1 / S2 Division of Labor (Zero Judgment Cosplay)
- **Pure S0 Facts & Safety ONLY:** Blood S0 owns `<5ms` deterministic parsing, schema validation, SHA-256 integrity, Bucket-A safety guards, AST/file slicing, and receipt serialization. **NEVER** write keyword-regex judgment cosplay in `.blood` to simulate semantic reasoning!
- **Hand Meaning to S1 & S2:** Route ambiguity, nuance, and calibrated decisions to hosted `jev-1.16.0` S1 (`JEV_API_BASE` from `fractalpus.config.json`, 3-outcome `act` / `escalate` / `hold`, `SS-09..SS-11` perturbation checks) and uncapped OpenRouter Embedded S2 (`deepseek/deepseek-v4.1-flash-1214:floor`, `provider.sort="price"`).
- **Auto-Composer Crystallization (Rev 82 Autonomic Brain — Zero Babysitting):** `fractalpus-native` `<5ms` S0 dispatch auto-engages behind fail-closed SHA-256 verification and automatic Python fallback; Auto-Composer (`smartscript.v2` DAGs) autonomically crystallizes repeated `>= 2x` hot paths into pipeable Blood S0 (or Mojo) kernels (`$0` local execution) scoped by `fractalpus architect cones`, while the `BLOOD_CALLS` `4×` circuit breaker and teardown `blood cache prune` self-govern without manual babysitting.
- **Python/Blood Lockstep Parity (Anti-Hardcoding Law):** NEVER hardcode stale byte/node caps (such as legacy `799` caps in `ppr.blood`) or frozen role sets inside `.blood`. Derive limits, role matrices (`pcp/roles/*.md`), and policy patterns dynamically from shared config/manifests in lockstep with Python.
- **Explicit Context & Receipt Integrity:** In `hooks/guards_extended.blood`, always verify PR heads against the explicit target SHA and explicit repository (never silently accept optional/stale receipts or share one checkout's receipt across multiple PR commands), and honor explicit command working directories rather than blindly assuming `event.cwd`.

### Paired Python-vs-Blood Latency, Differential I/O Parity & Honest Receipts
Before activating any native cutover, run the paired Python-vs-Blood benchmark & `OracleCutoverGate` (`e_value >= 20.0`, 100% Bucket-A vector parity):

```bash
fractalpus blood-bench --verify --compile --prune-cache --json
fractalpus native-cutover status --json
fractalpus native-cutover evaluate --binary hooks=fractalpus-native/target/release/fractalpus-native --json
fractalpus native-cutover activate --json          # fail-closed; rolls back to python_fallback on parity/SHA mismatch
fractalpus native-cutover rollback --reason "<why>" --json
fractalpus-native self-test --json
```

- **Honest Parity Law:** NEVER stamp `dispatch_native_verified` or claim `effective=true` when `verdict_verified_parity` is `false`, when `SHA256SUMS.txt` mismatches, or when execution fell back to Python. Always emit exact `used_native`, `verdict_verified_parity`, `binary_sha256`, and `fallback_reason` into `.ops/capability_ledger.jsonl`.
- **Zero-Mock Blood Testing:** Use typed effects (`provide { std.sys.MemFs, std.sys.Stdio.Capture, std.tasks.Tasks.Deterministic }`) and `std.Tape` — ban mock-tautology `TDD_THEATER`.

## Mandatory Pre-Alpha Blood Hazard Guards (All 10 Laws)

Every Fractalpus worker authoring, testing, or reviewing `.blood` code MUST enforce all 10 guards:

1. **Per-worker isolated `--db`:** Pass `--db <worktree_isolated_db>` on EVERY `blood` invocation to prevent store contention across parallel workers.
2. **Worktree teardown pruning:** Run `blood cache prune` on worktree teardown to mitigate the `v0.0.23` `v1/ws/` cache leak.
3. **Single-writer Windows `pkg/bsqlite`:** SQLite access via `pkg/bsqlite` is strictly owned by the singleton daemon (Windows `LockFileEx` refuses shared cross-process WAL).
4. **Mandatory `std.SecureMap` on untrusted payloads:** Use `std.SecureMap` for all untrusted JSON, hook, MCP, and comms payloads. Unseeded `std.Map`, `std.Set`, and `std.OrderedMap` are banned on untrusted keys (HashDoS protection).
5. **Zero unaudited Blood crypto/TLS:** Do NOT use `std.crypto`, BLAKE3, `pkg/tls`, `pkg/merkle`, `pkg/jwt`, `pkg/bls`, `pkg/kzg`, or `pkg/secp256k1` for production secrets, HTTPS, or SLSA signing.
6. **Zero `std.Unsafe` in restricted crates (Zero-Unsafe Ring-Fence):** Zero `std.Unsafe` in `kernel/` (`caps: []`), `hooks/`, and all non-FFI crates (isolate FFI strictly to `sys_ffi/`).
7. **Windows preflight:** Verify `VCRUNTIME140.dll`, Clang 16+, `blood --version`, and a 1-second `blood check` — **NEVER run `blood doctor`**, which exits `2` on Windows!
8. **Keep Rust `crates/fractalpus-ghost-hands/` intact:** Retain `crates/fractalpus-ghost-hands/` behind the Blood Tier-A/B Effect Handler for Ghost Hands (`fractalpus hands`).
9. **Preserve pure-Python fallback:** Keep `hooks/*.py` / `fractalpus.cli` intact behind `scripts/dual_mode_dispatch.py` and `fractalpus/native_cutover/dispatcher.py` (with fail-closed SHA-256 verification) so broken/mismatched binaries fail closed to verified Python parity.
10. **`BLOOD_CALLS` telemetry & `4×` circuit breaker:** Log `BLOOD_CALLS` retry telemetry on every lane. Pause expansion automatically if retry ratio exceeds `4×` vs. Python baseline, Windows CI stays red `>72h`, or any ownership-soundness memory corruption is observed.

## Lookup-First Discipline & Toolchain Bootstrap

Never guess `std` or package signatures from memory. Query the pinned `v0.0.23` store before writing or editing `.blood` code:

- **List signatures by module/glob:** `blood --db <worktree_isolated_db> map --sig 'std.text.*'` (or `'std.*gzip*'`, `std/FILE.blood`).
- **Inspect exact definition & docs:** `blood --db <worktree_isolated_db> show --docs <SYM...>` (plain `show` adds struct fields/enum variants; `--callers` shows dependents).
- **Offline topic guides:** `blood --db <worktree_isolated_db> guide <topic|list>` (`std`, `packages`, `ffi`, `effects`, `bytes`, `concurrency`, `testing`, `ui`, `perf`, `style`, `naming`, `upgrading`).
- **Toolchain bootstrap & Windows preflight:** Use `fractalpus-native/toolchain/bootstrap_blood.py` to install/verify the pinned `blood` toolchain (`VCRUNTIME140.dll`, Clang 16+, `blood --version`, 1-second `blood check` — never `blood doctor`).

## Write this

| Write | Not |
|---|---|
| `pub` exported items/fields; `priv` hidden | bare new items |
| `@derive(Copy)` / `linear struct` | `copy struct` |
| `let i: u64 = 0`; `i += 1` | `let mut` |
| `loop (i: u64 = 0) { ... continue(i + 1) }` | `recur(..)` |
| `provide { std.mem.Arena } { .. }` | `region { .. }` |
| `s.len()`, `v.len()`, `m.len()` | `s.len` |
| `get_view` / `get_cloned` (`get` fails, `[i]` traps) | `v.get(i)?` |
| `dbg(expr)` (stderr; banned in external deps) | ad-hoc prints |
| `std.sys.Stdio.write_out(s)?` (in `Host`) | `std.os.print` (needs FFI) |
| `pub fn main() -> u8`: the exit status | `std.os.exit(1)` (needs FFI) |
| `std.os.args()[0]`: the first argument, not the program's name | `std.os.args()[1]` |
| `.Some(x)`, `.None`, `.Ok(x)`, `.Err(e)` | `Option.Some { value: x }` |
| `f() catch { E { .. } => v }`, `f() ?? v` | `catch { _ => () }` |
| `f(mut x)`, `f(move x)` (dot `mut` is automatic) | `f(x)` for `mut`/`move` |
| `fn f(x: T) -> U needs { S } fails { E }` | `needs`/`fails` before `-> U` |
| `if x is .Some(v)`, `let .Some(v) = x else { return }` | 2-arm `match` -> `bool` |
| `std.u64.MAX`, `fail .BadInput` | `u64::MAX`, `fail MyError.BadInput` |
| `'\n'`, `x + 1`, `[]`, `Map.new()` (omit inferred types) | `10u8`, `Vec.new<T>()` |
| `x.to_u64()`, `"hi $name (${u.age + 1})"`, `s.push(t)` | `as`, `"$u.age"`, `+` on `str` |
| `for i in 0..n`, `1..=n`; `match` guards `x if ...` | typed binder / range patterns |
| `xs.filter { x => x.ok }`, `A -> B`, `ensures { r => r > 0 }` | `\|x\|`, `\|A\| -> B` |

Closures (`v0.0.17`+): `retry() { ... }` for 0-arg; parens in `if`/`while`/`match`/`for` headers ([language.md](references/language.md#closures)). `@prelude` (`Vec`, `Option`, `Map`, `Ordering`, struct `NotFound`) resolves bare. Idioms: `std.mem.take`/`replace`, `Vec.replace`/`take`, `errdefer`/`defer`, `@ptr` FFI slices, `std.bytes.validate_utf8`, `to_str()` owns, `r"..."`/`"""`, `@overflow(wrap)` for wrapping math only, `@budget(max_heap_allocs: 0)` in test wrappers, `.clear()` loop reuse. No trailing `;`.

## Everyday `std` signatures

Same as `blood guide std` (regen via `blood.drive.sync_skill_std_doc_main`):

<!-- BEGIN GENERATED: guide-std -->
```text
Blood std (exact sigs; params borrow unless mut/move; `blood map --sig std/FILE.blood`)
CLI: pub fn main() fails { std.sys.IoError, std.Malformed } { provide { std.sys.Host } { let a = std.os.args(); let s = if a.len() > 0 { std.sys.Fs.read_text(a[0])? } else { std.sys.Stdio.read_all_bytes(std.u64.MAX)?.to_str()? }; std.sys.Stdio.write_out(s)? } }
str/std.text ("$x" "${e}"; .clone()->str; s[a..b]->view str traps utf8_boundary; see .chars()/.floor_char_boundary):
  .len()->u64 .byte(u64)->u8 .is_empty()->bool .starts_with(str)->bool .ends_with(str)->bool .contains(str)->bool
  .find(str)/.find_from(str,u64)->u64 fails { NotFound } mut .push(str)
  .trim()->str .split(str)->Vec<str> .lines()->Vec<str> .replace(str,str)->str
  std.text: join(Vec<str>,str)->str show<T:Show>(T)->str push_u64(mut s:str,u64) push_i64(mut s:str,i64)
  from_utf8(Vec<u8>)/from_utf8_slice([u8])->str fails { Malformed }
  .chars()->std.text.Chars (for c:u32) .is_char_boundary(u64)->bool .floor_char_boundary(u64)->u64 std.text.decode_char(str,u64)->std.text.Decoded
std.bytes.Bytes (auto-borrows [u8]; std.bytes.of_str(str)->Vec<u8>):
  Bytes.new()->Bytes Bytes.with_capacity(u64)->Bytes .len()->u64 .is_empty()->bool .view_of()->[u8]
  mut: .push_byte(u8) .push_str(str) .push_bytes([u8]) .push_u64(u64) .push_i64(i64) (decimal text)
  mut: .push_u{16,24,32,64}_{le,be} (raw bytes) .clear() .slice_mut(u64,u64)->[u8]
  .to_str()->str fails { Malformed } | Bytes.into_vec(move b:Bytes)->Vec<u8>
std.Vec<T> (prelude, no std.collections; auto-borrows [T]; v[i] traps):
  [] Vec.new<T>()/Vec.with_capacity<T>(u64)/Vec.filled<T>(u64,move T)->Vec<T> .len()->u64 .is_empty()->bool .contains(T)->bool
  mut: .push(move x:T) .pop()->T fails { NotFound } .clear() .sort() .sort_by((T,T)->Ordering fails E) fails E
  .get(u64)->T fails { NotFound } .get_view(u64)->Option<view T> .get_cloned(u64)->Option<T>
  .slice(u64,u64)->Vec<T> .view_of()->[T] .items.slice_mut(u64,u64)->[T]
std.Map<K,V> & std.Set<T> (prelude; K/T: Eq+Hash; Map keeps insertion order until .remove; mut .shift_remove(K)->Option<V> keeps it):
  Map.new<K,V>()->Map<K,V> mut .insert(move k:K,move v:V) mut .remove(K)->Option<V> .len()->u64 .contains(K)->bool
  .get(K)->V fails { NotFound } .lookup(K)->Option<V> .get_view(K)->Option<view V> .keys_view()->[K] .for_each((K,V)->() fails E) fails E
  std.OrderedMap<K,V> (not prelude; keeps order on .remove): std.OrderedMap.new<K,V>() mut .insert(move k:K,move v:V) mut .remove(K)->Option<V> .get/.get_cloned/.get_view .for_each
  Set.new<T>()->Set<T> mut .insert(move x:T)->bool mut .remove(T)->bool .contains(T)->bool .len()->u64 .items_view()->[T]
std.num: parse_u64(str)->u64/parse_i64(str)->i64 fails { Malformed, std.Overflow } | parse_f64(str)->f64 fails { Malformed }
  min/max(move a:T,move b:T)->T clamp(move x:T,move lo:T,move hi:T)->T | .to_u64/i64/f64/u8()
Option<T> & Result<T,E> (try { f()? } catch { E{..}=>.. }; try f()->Result<T,E>):
  .Some(v)/.None o??fb let .Some(v)=o else{..} .is_some()->bool .is_none()->bool
  move o: .unwrap_or(move fb:T)->T .map((move T)->U fails E)->Option<U> fails E
  Result: ? propagates .is_ok()->bool .is_err()->bool | move r: .ok()->Option<T> .err()->Option<E>
std.sys.Fs (needs { std.sys.Fs }; in Host; all fail { std.sys.IoError }):
  read_text(str)->str fails { std.sys.IoError, Malformed } read(str)->Vec<u8> write(str,Vec<u8>) std.sys.write_text(str,str)
  list(str)->Vec<std.sys.DirEntry> exists(str)->bool make_dir_all(str) open(str,std.sys.OpenHow)->std.os.Fd close(move fd:std.os.Fd)
std.sys.Stdio/Env/Process (in Host) | std.os (Libc NOT in Host):
  Stdio: eprintln(str) | fails { std.sys.IoError }: read_in(mut std.bytes.Bytes)->u64 (0=EOF) write_out([u8])
  Env: var(str)->Option<str> arg(u64)->Option<str>
  Process: run(std.sys.command(str))->std.sys.Output fails { std.sys.IoError, std.sys.Nonzero } | std.sys.spawn_io doesn't wait
  std.os: args()->Vec<str> needs { std.sys.Env } | print/eprint(str) needs { std.os.Libc } fails { std.os.Errno } | env(str)->str needs { std.sys.Env } fails { NotFound }
std.json (@derive(std.Json); field @std.Json(omit_empty)): encode<T:std.Json>(T)->str decode<T:std.Json>(str)->T fails { std.json.Bad }
  Cursor.new([u8])->Cursor | fails { std.json.Bad }: .field(str)->Cursor .as_u64()->u64
  format_pretty(str)/format_pretty_with(str,PrettyOptions)->str fails { std.json.Bad } encode_pretty_into<T:std.Json>(T,PrettyOptions,mut std.bytes.Bytes)
  push_str_with(mut std.bytes.Bytes,str,PutStrOptions) PrettyOptions{indent:u64=2,max_output:u64=0} PutStrOptions{escape_del:bool=false,escape_non_ascii:bool=false}
std.path: join(str,str)->str parent(str)->str fails { NotFound } normalize(str)->str relative(base:str,p:str)->str OsPath.from_str(str)->OsPath | cli.RawOperand
tests: std.r#test.TempDir.with_prefix(str)->TempDir needs { std.sys.Env, std.sys.Fs } fails { std.sys.IoError } .close(move t) needs { std.sys.Fs } fails { std.sys.IoError } | provide { std.sys.MemFs } | UI: pkg/ui/app ui.app.run
```
<!-- END GENERATED: guide-std -->

## Already Exists

Add a `Dep` instead of reimplementing (`blood guide packages`):

- **Data:** `pkg/bsqlite` `pkg/sql` `pkg/pg` `pkg/kv` `pkg/parquet` `pkg/gguf` `pkg/git` `pkg/arrow` `pkg/bitmap` `pkg/cache` `pkg/graph` `pkg/redis` `pkg/sketch` `pkg/trie`
- **Formats:** `pkg/csv` `pkg/toml` `pkg/yaml` `pkg/xml` `pkg/md` `pkg/pdf` `pkg/svg` `pkg/mermaid` `pkg/binfmt` `pkg/proto` `pkg/config` `pkg/cbor` `pkg/msgpack` `pkg/semver` `pkg/html`
- **Archives:** `pkg/brotli` `pkg/lz4` `pkg/xz` `pkg/zip` `pkg/tar` `pkg/snappy`
- **Net:** `pkg/http` `pkg/tls` `pkg/grpc` `pkg/quic` `pkg/jsonrpc` `pkg/jwt` `pkg/mcp` `pkg/ratelimit`
- **Text:** `pkg/regex` `pkg/diff` `pkg/fuzzy` `pkg/syntax` `pkg/grammar` `pkg/tree_sitter` `pkg/ansi`
- **UI/media:** `pkg/ui` `pkg/tui` `pkg/terminal` `pkg/vt` `pkg/pty` `pkg/image` `pkg/audio` `pkg/flac` `pkg/ffv1` `pkg/color` `pkg/gpu` `pkg/shader` `pkg/materials` `pkg/motion` `pkg/noise`
- **Math/crypto/time:** `pkg/math` `pkg/blas` `pkg/uint` `pkg/kmeans` `pkg/bls` `pkg/kzg` `pkg/merkle` `pkg/secp256k1` `pkg/time` `pkg/timeline` `pkg/schedule` `pkg/decimal` `pkg/rational`
- **OS/tooling:** `pkg/core` `pkg/abi` `pkg/objc` `pkg/jni` `pkg/log` `pkg/pool` `pkg/walk` `pkg/watch` `pkg/verify` `pkg/metrics` `pkg/otel` `pkg/lua`

## A project

Needs **Clang 16+** (`$BLOOD_CC`); **macOS 15+** arm64, **Linux x86-64-v3**, or **Linux arm64** (optional archive; built binaries need Armv8.2 dotprod, `BLOOD_CPU=generic` drops it). Start: `blood new app && cd app && blood test`. Minimal: `Package { name: "app" }`. Manifests, workspaces, `caps`, `std-store`: `blood guide packages`; C/`Ptr`: `blood guide ffi`; services/layers: `blood guide effects`.

## Ownership

- **Zero-RC 24B buffers:** `buf<T>` (`{ ptr, len, cap }`) and `str` (<=23B inline); `Vec`/`Box<T>` wrap one buffer; recursive enum cells are uniquely owned (stackless `.clone()`). No hidden refcounts/CoW.
- **Sharing:** `Shared<T>`, `Channel<T>`/`Sink<T>`, `std.sys.Waker` use atomic RC. `Shared<T>` is `linear` (`release*`, `try_unwrap_mutex`); call `x.share()` inside `fork { ... }`. Linear `Vec`: `Vec.new_linear<T>()`, `push_linear`/`pop_linear`, `drain_with`.
- **Modes:** bare borrows; `mut` exclusive; `move` takes ownership. Views do not keep buffers alive.

## Naming

No stutter (`csv.parse`), `Owner.Companion`, `Error`/`Owner.Error`/`FooError`, `Options`/`Config`, `as_`/`to_`/`into_`/`from_*`, `blood-lint.json` `{"lexicon": true}` -> `blood guide naming`.

## Pitfalls

- `Map`/`Set`/`OrderedMap` are unseeded (not HashDoS-safe); use `std.SecureMap` for untrusted keys.
- `//`/`///` only (`/* */` refused); one statement/line; empty block is `{}`. `for x in mut xs` forbids aliasing `xs`.
- Stored closures (`fn(..)`) can't capture; `layer` can't capture `mut` borrow. `defer` runs on structured exits, not traps.
- `callee_facts` is a cascade (fix first fault); annotate one side of untyped literals; `match` copies enum payloads (use flat non-`Copy` struct/`std.crypto.Secret` for `volatile_zero`); `blood test` exits `2` on zero matches. [traps.md](references/traps.md).

## The CLI

`blood --help` / `--help-all` / `blood VERB -h`. Piped output is compact. `check`, `test` (without `--update`), and `build` preserve files byte-for-byte. Non-test files run sibling `*_tests.blood` + 1-hop callers (widening if none match and none were refused). By default, a bare name picking `>500` tests, or widening by `>500`, needs `--all-reaching` (or `BLOOD_TEST_ALL_REACHING=1`). Outside `--list`, cache hits can lift the cap.

| Question | Command (`blood [--db DIR] [--store-branch NAME] ...`) |
|---|---|
| Start, learn, inspect | `new [PATH] [--name PKG] [--lib \| --workspace]` / `guide [topic\|list]` / `show [--sig \| --docs \| --callers \| --expanded] SYM...` |
| Bind the checkout | `load DIR` (a plain load checks the whole checkout) |
| Check, lint | `check [PATH\|SYM...]` / `lint [--fix [--dry-run]] [--dead [--entry NAME]...] [NAME\|FILE...]` / `rewrite (--to VER\|--pass NAME\|RULES.blood)` |
| Signatures and structure | `map [PATH\|GLOB...] [--sig] [--docs] [--all] [--deps] [--outline] [--kind fn\|type\|trait\|impl\|test]` |
| Tests | `test [TARGET...] [-k TEXT] [--all-reaching] [--list] [--dev \| --release] [--guard[=underflow]] [--seed N \| --seeds N\|START:COUNT \| --fuzz N\|Ns \| --replay TOKEN] [--trials N] [--shrink-probes N] [--engine vm\|native] [--trace] [--timeout SEC\|TEST=SEC]... [--show-output] [--update] [--slowest N]` |
| Build and measure | `build [ENTRY] [-o OUT] [--dev] [--emit exe\|dylib\|cdylib\|staticlib\|ir] [--target TRIPLE]` / `build --std-store DIR` / `run [--dev \| --release] [--symbols] [--target TRIPLE] [ENTRY \| FILE.blood] [-- ARGS...]` / `bench [-k SUBSTR] [--compare REF]` / `profile ENTRY [--alloc] [--heap-live] [--compare TAG\|PATH]` |
| Packages, cache and toolchains | `pkg add\|remove\|update\|lock\|fetch\|why\|info` / `cache prune [--max-gb N] [--dry-run]` / `toolchain install <ver>\|list\|default <ver>\|use <ver>` / `update [--check] [--offline]` / `daemon start\|stop\|status\|serve [--stdio]` / `lsp` |

Global flags: `--db`, `--store-branch` (not `test`), `--json`, `--color`, `--no-color`, `--format=tty|compact|json`, `--frozen`, `--self-profile[-json]`, `--self-profile-trace`, `--all-errors`. `BLOOD_DAEMON=1` opts into resident daemon (`check`/`build`).

## Install

**Recommended (installer):**
- **macOS 15+ arm64 / Linux x86-64-v3 (glibc 2.27+):** check [Releases](https://github.com/anomalyco/blood/releases) for a matching latest-release archive, then download, inspect, and run `https://raw.githubusercontent.com/anomalyco/blood/HEAD/tools/install/install.sh` (`sh install.sh`). It installs `blood` and its precompiled `std-store` into `~/.blood` (SHA-256 verified, atomic staging). Then run `export PATH="$HOME/.blood/bin:$PATH"` and `blood --version`. Update later with `blood update` (`blood update --check` only checks; manages installs under `~/.blood/toolchains`).
- **Linux arm64 (glibc 2.27+):** `install.sh`, `blood update`, and downloads of missing pinned versions use the `linux-arm64` archive when a release has one.
- **Windows 10/11 x86-64-v3 (experimental in `0.x`):** native builds need Clang 16+, `lld-link`, MSVC C++ Build Tools, Windows SDK. If [Releases](https://github.com/anomalyco/blood/releases) has a Windows ZIP, download, inspect, and run `https://raw.githubusercontent.com/anomalyco/blood/HEAD/tools/install/install.ps1` in PowerShell 5.1 or 7 (`powershell -File install.ps1` or `pwsh -File install.ps1`); it adds `$env:LOCALAPPDATA\Programs\Blood\bin` to user `PATH`. Open a new terminal and run `blood --version`. Otherwise see `docs/windows-bootstrap.md` in the Blood repo.

## Where to read next

| Need | Read |
|---|---|
| One topic, offline | `blood guide packages\|ffi\|effects\|bytes\|concurrency\|testing\|ui\|perf` |
| A `std` function | Signatures above; in a project, `blood map --sig 'std.text.*'` or `'std.*gzip*'` |
| One definition | `blood show --docs std.sys.run_bytes std.time.parse_rfc3339`; plain `blood show` adds fields/variants |
| A package | `README.md` under `pkg/`, or `blood map --sig 'csv.*'` once added |
| A whole program | `examples/` |
| Language rules, errors, surprises | `references/{language,errors,traps}.md` |
| Style and naming | `blood guide style\|naming` |
| Upgrading Blood | `blood guide upgrading` (`UPGRADE.md`, `api-diff.txt`, `blood rewrite`, `blood pkg update`) |
