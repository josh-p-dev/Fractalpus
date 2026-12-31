# Thin Win32 GUI Trampoline (`fractalpus-nativew.exe`)

`nativew_trampoline.c` is a tiny (`<= 100 KB`), zero-dependency Win32 GUI-subsystem
(`wWinMain`) launcher for Windows. It resolves its own directory via `GetModuleFileNameW`,
locates sibling `fractalpus-native.exe`, forwards command-line arguments verbatim
(skipping `argv[0]`), spawns the sibling with `CREATE_NO_WINDOW` while inheriting valid
redirected stdio handles (`STARTF_USESTDHANDLES`), waits for exit, and returns the exact
child exit code.

## Building

```bash
python fractalpus-native/launcher_gui/build_trampoline.py --output dist/fractalpus-nativew.exe
```

`build_trampoline.py` auto-detects `x86_64-w64-mingw32-gcc`, `gcc`, `clang`, or `cl`,
applies size-optimization flags, and verifies both the PE magic (`MZ`) and the
`100 KB` ceiling (`THIN_GUI_TRAMPOLINE_MAX_BYTES`). If no C compiler is installed, it
exits `0` with `{"status": "skipped"}`.

## Audit Helper

Use `fractalpus.native_cutover.manifest.check_gui_trampoline_size(path)` to verify an
existing trampoline binary against the `100 KB` PE budget.
