// Only the optional qt_wall and qt_identity binaries need Qt or a C++ compiler.
use std::{env, path::PathBuf, process::Command};

fn main() {
    println!("cargo:rerun-if-changed=native/qt_wall/bridge.cpp");
    println!("cargo:rerun-if-changed=native/qt_identity/bridge.cpp");
    println!("cargo:rerun-if-env-changed=QTDIR");
    println!("cargo:rerun-if-env-changed=CXX");
    if env::var_os("CARGO_FEATURE_QT").is_none() {
        return;
    }

    let is_windows = env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("windows");
    if is_windows && env::var_os("QTDIR").is_none() {
        let has_qt = Command::new("pkg-config")
            .args(["--exists", "Qt5Widgets"])
            .status()
            .map(|s| s.success())
            .unwrap_or(false);
        if !has_qt {
            return;
        }
    }

    let cxx = env::var("CXX").unwrap_or_else(|_| "g++".to_owned());
    let mut qt_cflags: Vec<String> = Vec::new();
    let libs = if let Some(prefix) = env::var_os("QTDIR") {
        // Also works for locally unpacked Debian qtbase5-dev headers when
        // the matching Qt runtime is installed but the linker symlinks aren't.
        let include = PathBuf::from(prefix).join("include");
        let target = Command::new(&cxx).arg("-dumpmachine").output().unwrap();
        let arch = String::from_utf8(target.stdout).unwrap();
        let qt = [
            include.join(arch.trim()).join("qt5"),
            include.join("qt5"),
            include,
        ]
        .into_iter()
        .find(|p| p.join("QtWidgets/QWidget").is_file())
        .expect("QTDIR must point at the Qt 5 prefix containing include/");
        for dir in ["", "QtCore", "QtGui", "QtWidgets"] {
            qt_cflags.push("-isystem".to_owned());
            qt_cflags.push(qt.join(dir).to_string_lossy().into_owned());
        }
        "-l:libQt5Widgets.so.5 -l:libQt5Gui.so.5 -l:libQt5Core.so.5".to_owned()
    } else {
        let pkg = |flag: &str| {
            let out = Command::new("pkg-config")
                .args([flag, "Qt5Widgets"])
                .output()
                .expect("Install pkg-config or set QTDIR");
            assert!(out.status.success(), "Install qtbase5-dev or set QTDIR");
            String::from_utf8(out.stdout).unwrap()
        };
        qt_cflags.extend(pkg("--cflags").split_whitespace().map(str::to_owned));
        pkg("--libs")
    };

    let out_dir = PathBuf::from(env::var_os("OUT_DIR").unwrap());
    let targets = [
        ("qt_wall", "native/qt_wall/bridge.cpp", "bridge_wall.o"),
        (
            "qt_identity",
            "native/qt_identity/bridge.cpp",
            "bridge_identity.o",
        ),
    ];

    for (bin_name, src, obj_name) in targets {
        let obj = out_dir.join(obj_name);
        let mut cc = Command::new(&cxx);
        cc.args([
            "-std=c++17",
            "-O2",
            "-fPIC",
            "-Wall",
            "-Wextra",
            "-c",
            src,
        ]);
        cc.args(&qt_cflags);
        assert!(
            cc.arg("-o").arg(&obj).status().unwrap().success(),
            "Qt bridge compilation failed for {bin_name} ({src})"
        );
        let link = |arg: &str| println!("cargo:rustc-link-arg-bin={bin_name}={arg}");
        link(obj.to_str().unwrap());
        for flag in libs.split_whitespace() {
            link(flag);
        }
        link("-lstdc++");
    }
}
