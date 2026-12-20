#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
cargo build --release --locked --offline --features qt --bin qt_identity
exe="${CARGO_TARGET_DIR:-target}/release/qt_identity"
"$exe"
if output=$("$exe" --mutate-widget-only 2>&1); then
    echo "FAIL: the widget-only mutant survived" >&2
    exit 1
fi
case "$output" in
    *"case recycled_widgets changed the wrong record"*) echo 'PASS: recycled_widgets killed the widget-only mutant' ;;
    *) echo "$output" >&2; exit 1 ;;
esac
