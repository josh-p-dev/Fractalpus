"""Evaluator-private corpus and independent, offline OSS compatibility oracles.

Live replay needs git and the selected language toolchain (Python, rustc, Go
1.18+ or Node 24). Only the frozen upstream source is run, never a submission.
Run live replays in a disposable worker with no credentials.
"""

from __future__ import annotations

import base64
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import unicodedata
from collections.abc import Mapping
from copy import deepcopy
from decimal import Decimal, ROUND_HALF_EVEN, ROUND_HALF_UP
from pathlib import Path, PureWindowsPath


def _load_manifest() -> tuple[dict, ...]:
    rows = json.loads(
        Path(__file__).with_name("manifest_24_clusters.json").read_text("utf-8")
    )
    expected = {
        f"{prefix}{i:02}": pillar
        for prefix, pillar in zip(
            "ABC",
            ("unfamiliar_oss", "hidden_mechanism_world", "astra_counterexample_trap"),
        )
        for i in range(1, 9)
    }
    if len(rows) != 24 or {r["id"]: r["pillar"] for r in rows} != expected:
        raise ValueError("expected exactly eight distinct IDs per pillar")
    if any(
        not r["task"]
        or not r["oracle"]
        or not re.fullmatch("[a-f0-9]{64}", r["fixture_sha256"])
        for r in rows
    ) or len({r["fixture_sha256"] for r in rows}) != len(rows):
        raise ValueError("unspecified task, oracle or duplicate fixture")
    oss = [r for r in rows if r["id"].startswith("A")]
    if len({r["repo_url"] for r in oss}) != 8 or any(
        not re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+\.git", r["repo_url"])
        or not re.fullmatch("[a-f0-9]{40}", r["revision"])
        or not r["fixture"]
        for r in oss
    ):
        raise ValueError("invalid repository, unpinned revision or empty fixture")
    return tuple(rows)


def oss_challenge(cluster: dict) -> dict:
    return {
        **{key: cluster[key] for key in ("task", "repo_url", "revision", "language")},
        "inputs": deepcopy(cluster["fixture"]),
        "response_format": '{"outputs": [one result per input in order]}',
    }


def _version(raw: str) -> str:
    """Independent PEP 440 normalization for the release forms in these cases."""
    public, _, local = raw.lower().lstrip("v").partition("+")
    epoch, _, core = public.rpartition("!")
    release, suffix = re.fullmatch(r"(\d+(?:\.\d+)*)(.*)", core).groups()
    result = f"{int(epoch)}!" if epoch and int(epoch) else ""
    result += ".".join(str(int(n)) for n in release.split("."))
    if re.fullmatch(r"-\d+", suffix):
        suffix = ".post" + suffix[1:]
    while suffix:
        tag, num, suffix = re.fullmatch(
            r"[-_.]?([a-z]+)[-_.]?(\d*)(.*)", suffix
        ).groups()
        tag = {
            "alpha": "a",
            "preview": "rc",
            "c": "rc",
            "post": ".post",
            "dev": ".dev",
        }.get(tag, tag)
        result += tag + str(int(num or 0))
    if local:
        result += "+" + ".".join(
            str(int(s)) if s.isdigit() else s for s in re.split("[-_.]", local)
        )
    return result


def _windows(case: list) -> list:
    values, width, *padding = case
    count = len(values) if padding else len(values) - width + 1
    padded = values + padding * width
    return [padded[i : i + width] for i in range(count)]


def _widths(s: str) -> list[int]:
    # In this revision ambiguous Greek letters stay narrow in CJK mode.
    cells = [c for c in s if not unicodedata.combining(c) and c != "\u200b"]
    width = sum(1 + (unicodedata.east_asian_width(c) in ("W", "F")) for c in cells)
    extra = sum(
        unicodedata.east_asian_width(c) == "A"
        and not unicodedata.name(c).startswith(("GREEK ", "LATIN ", "CYRILLIC "))
        for c in cells
    )
    return [width, width + extra]


def _enum(pairs: list) -> list:
    obj = dict(pairs)
    keys = sorted(obj, key=lambda k: int(k) if k.isdecimal() else 2**32)
    return [obj[k] for k in keys if not isinstance(obj.get(str(obj[k])), int)]


def _size(n: int, base: int) -> str:
    if n < 10:
        return f"{n} B"
    units = ("B", "kB", "MB") if base == 1000 else ("B", "KiB", "MiB")
    exp = next(i for i in range(len(units)) if n < base ** (i + 1))
    scale = base**exp
    value = ((20 * n + scale) // (2 * scale)) / 10
    return f"{value:.{int(value < 10)}f} {units[exp]}"


def _ledger(pair: list) -> list[str]:
    amount, places = pair
    out = []
    for rounding in (ROUND_HALF_EVEN, ROUND_HALF_UP):
        value = Decimal(amount).quantize(Decimal(1).scaleb(-places), rounding=rounding)
        out.append(format(value.normalize(), "f") if value else "0")
    return out


def _go_driver(cid: str) -> str:
    package, body = {
        "A05": (
            "dustin/go-humanize",
            """
            n := uint64(item.(float64))
            out = append(out, []string{lib.Bytes(n), lib.IBytes(n)})""",
        ),
        "A06": (
            "shopspring/decimal",
            """
            pair := item.([]interface{})
            d, err := lib.NewFromString(pair[0].(string))
            if err != nil { panic(err) }
            p := int32(pair[1].(float64))
            out = append(out, []string{d.RoundBank(p).String(), d.Round(p).String()})""",
        ),
    }[cid]
    return f"""package main
import ("encoding/json"; "os"; lib "github.com/{package}")
func main() {{
    var values []interface{{}}
    if err := json.NewDecoder(os.Stdin).Decode(&values); err != nil {{ panic(err) }}
    var out [][]string
    for _, item := range values {{ {body}
    }}
    if err := json.NewEncoder(os.Stdout).Encode(out); err != nil {{ panic(err) }}
}}
"""


_PY_DRIVERS = {
    "A01": """sys.path.insert(0, 'src')
from packaging.version import Version
print(json.dumps([str(Version(raw)) for raw in values]))""",
    "A02": """sys.path.insert(0, '.')
from boltons.iterutils import windowed
print(json.dumps([windowed(iter(items), *args) for items, *args in values]))""",
}

_TS_DRIVERS = {
    "A07": """import {encodeBase32} from './encoding/base32.ts';
console.log(JSON.stringify(values.map(x => encodeBase32(new Uint8Array(x)))));""",
    "A08": """import {util} from './src/helpers/util.ts';
console.log(JSON.stringify(values.map(x => util.getValidEnumValues(Object.fromEntries(x)))));""",
}

_RUST_DRIVERS = {
    "A03": (
        "itoa",
        "2018",
        r"""
    let mut buf = itoa::Buffer::new();
    for hex in std::env::args().skip(1) {
        let word = u128::from_str_radix(&hex, 16).unwrap();
        let n = i128::from_le_bytes(word.to_be_bytes());
        println!("{:?}", buf.format(n));
    }""",
    ),
    "A04": (
        "unicode_width",
        "2021",
        r"""
    use unicode_width::UnicodeWidthStr;
    for s in std::env::args().skip(1) {
        println!("[{},{}]", s.width(), s.width_cjk());
    }""",
    ),
}


_LIVE_ENV_ALLOWLIST = (
    "PATH",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "SYSTEMDRIVE",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
)
_SUBPROCESS_KWARGS = {"creationflags": 0x08000000} if os.name == "nt" else {}


def _scrubbed_live_env(
    scratch_root: Path, base_env: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Build a minimal, credential-free environment isolated inside scratch_root."""
    source = os.environ if base_env is None else base_env
    home_dir = scratch_root / "home"
    temp_dir = scratch_root / "tmp"
    home_dir.mkdir(parents=True, exist_ok=True)
    temp_dir.mkdir(parents=True, exist_ok=True)
    gitconfig = scratch_root / "empty.gitconfig"
    if not gitconfig.exists():
        gitconfig.write_text("", encoding="utf-8")

    # Case-insensitive lookup on Windows so Path/PATH/SystemRoot are preserved
    # without inheriting any credentials, tokens, or GIT_* overrides.
    if os.name == "nt":
        lookup = {k.upper(): v for k, v in source.items()}
        env = {k: lookup[k] for k in _LIVE_ENV_ALLOWLIST if k in lookup}
    else:
        env = {k: source[k] for k in _LIVE_ENV_ALLOWLIST if k in source}

    env.update(
        HOME=str(home_dir),
        USERPROFILE=str(home_dir),
        APPDATA=str(home_dir),
        LOCALAPPDATA=str(home_dir),
        XDG_CONFIG_HOME=str(home_dir),
        XDG_CACHE_HOME=str(home_dir),
        TEMP=str(temp_dir),
        TMP=str(temp_dir),
        TMPDIR=str(temp_dir),
        PYTHONNOUSERSITE="1",
        PYTHONDONTWRITEBYTECODE="1",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=str(gitconfig),
        GIT_TERMINAL_PROMPT="0",
        GIT_ALLOW_PROTOCOL="https",
        GOWORK="off",
        GOPROXY="off",
        GOTOOLCHAIN="local",
        GOCACHE=str(scratch_root / "gocache"),
        GOPATH=str(scratch_root / "gopath"),
    )
    return env


def _live(row: dict) -> list:
    if row not in _load_manifest():
        raise ValueError("refusing an unregistered upstream revision or fixture")
    cid, sha = row["id"], row["revision"]
    with tempfile.TemporaryDirectory(prefix="rev56-") as tmp:
        tmp_path = Path(tmp)
        root = tmp_path / "repo"
        scratch = tmp_path / "scratch"
        root.mkdir()
        scratch.mkdir()
        live_env = _scrubbed_live_env(scratch)
        expected_root = root.resolve()

        def run(*args: str, data: str = "") -> str:
            proc = subprocess.run(
                args,
                cwd=root,
                input=data,
                encoding="utf-8",
                capture_output=True,
                timeout=180,
                env=live_env,
                **_SUBPROCESS_KWARGS,
            )
            if proc.returncode:
                raise RuntimeError(f"{cid} {args[0]} failed: {proc.stderr[-1000:]}")
            return proc.stdout

        run("git", "init", "-q")
        toplevel = Path(run("git", "rev-parse", "--show-toplevel").strip()).resolve()
        if toplevel != expected_root:
            raise RuntimeError(f"{cid}: git checkout root escaped temporary directory")
        run("git", "fetch", "--quiet", "--depth=1", "--no-tags", row["repo_url"], sha)
        run("git", "checkout", "--quiet", "--detach", "FETCH_HEAD")
        if Path(run("git", "rev-parse", "--show-toplevel").strip()).resolve() != expected_root:
            raise RuntimeError(f"{cid}: git checkout root drifted after checkout")
        if run("git", "rev-parse", "HEAD").strip() != sha:
            raise RuntimeError(f"{cid}: upstream SHA mismatch")
        data = json.dumps(row["fixture"])
        if cid in _PY_DRIVERS:
            source = (
                "import json, sys\nvalues = json.load(sys.stdin)\n" + _PY_DRIVERS[cid]
            )
            return json.loads(run(sys.executable, "-I", "-B", "-c", source, data=data))
        if cid in _TS_DRIVERS:
            source = "import fs from 'node:fs';const values=JSON.parse(fs.readFileSync(0));\n"
            return json.loads(
                run(
                    "node",
                    "--experimental-transform-types",
                    "--input-type=module",
                    "-e",
                    source + _TS_DRIVERS[cid],
                    data=data,
                )
            )
        if cid in _RUST_DRIVERS:
            name, edition, body = _RUST_DRIVERS[cid]
            lib = f"lib{name}.rlib"
            run(
                "rustc",
                "--edition",
                edition,
                "--crate-type=rlib",
                "--crate-name",
                name,
                "src/lib.rs",
                "-o",
                lib,
            )
            (root / "driver.rs").write_text(
                "fn main() {" + body + "\n}", encoding="utf-8"
            )
            exe = root / ("driver.exe" if os.name == "nt" else "driver")
            run(
                "rustc",
                "--edition",
                edition,
                "--extern",
                f"{name}={lib}",
                "driver.rs",
                "-o",
                str(exe),
            )
            return [
                json.loads(line) for line in run(str(exe), *row["fixture"]).splitlines()
            ]
        if row["language"] == "Go":
            driver = root / "rev56" / "main.go"
            driver.parent.mkdir()
            driver.write_text(_go_driver(cid), encoding="utf-8")
            return json.loads(run("go", "run", "-mod=readonly", "./rev56", data=data))
        raise ValueError(cid)


def oss_oracle(cluster: dict, *, live: bool = False) -> dict:
    """Replay local reference calculations, optionally verifying upstream parity."""
    oracle = {
        "A01": _version,
        "A02": _windows,
        "A03": lambda s: str(int.from_bytes(bytes.fromhex(s), "little", signed=True)),
        "A04": _widths,
        "A05": lambda n: [_size(n, 1000), _size(n, 1024)],
        "A06": _ledger,
        "A07": lambda arr: base64.b32encode(bytes(arr)).decode("ascii"),
        "A08": _enum,
    }[cluster["id"]]
    outputs = [oracle(item) for item in cluster["fixture"]]
    if live and _live(cluster) != outputs:
        raise RuntimeError(f"{cluster['id']}: offline fixture disagrees with upstream")
    return {"outputs": outputs}


def verify_oss(cluster: dict, answers: dict) -> bool:
    try:
        return json.dumps(answers, allow_nan=False) == json.dumps(oss_oracle(cluster))
    except (TypeError, ValueError):
        return False


# Targeted probes identify boundary behavior. Scored traces use fresh compositions.
_PROBES = {
    "B01": ("abAB", ["aAA", "abAB", "aaAA", "abaAAB", "bBaAbB", "aaaAAA", "bbaBBA"]),
    "B02": (
        "01234567",
        [
            "001210",
            "036701",
            "73520",
            "3407",
            "4302167",
            "0451",
            "07654",
            "020102",
            "670175",
            "040",
            "03452",
        ],
    ),
    "B03": (
        "..1234",
        ["441", "4.1.1.1", "4...21", "2.3.2", "1....41", "4......4", "4.....31"],
    ),
    "B04": ("++pc!", ["+c!", "+p+c!", "++p!c!", "+p++pc!", "+pc+c!"]),
    "B05": ("ab!||", ["||a|", "a!|b|", "!!|", "abcd|abcde|", "abcde!|a|b|"]),
    "B06": ("abcABC", ["aaB", "aAB", "abABC", "ACbc", "ab", "aBC"]),
    "B07": (
        "01235678",
        ["5566", "67643222", "65656", "77113300", "66123122", "66000", "66333222"],
    ),
    "B08": ("0123456789", ["111", "234", "5270", "6668", "90112"]),
}


def _trajectory(cid, trace):
    if cid == "B01":
        queues = {"a": [], "b": []}
        epoch = committed = 0
        for event in trace:
            queue = queues[event.lower()]
            if event.islower():
                epoch += 1
                queue.append(epoch)
            elif queue and queue.pop(0) == epoch:
                committed += 1
            yield committed
    elif cid == "B02":
        top, bitmap = None, 0
        for seq in map(int, trace):
            delta = 1 if top is None else (seq - top) % 8
            if 0 < delta < 4:
                top = seq
                bitmap = ((bitmap << delta) | 1) & 7
                yield True
            else:
                bit = 1 << ((-delta) % 8)
                accepted = bit < 8 and not bitmap & bit
                if accepted:
                    bitmap |= bit
                yield accepted
    elif cid == "B03":
        thirds = 12
        for event in trace:
            debit = 0
            if event == ".":
                thirds = min(12, thirds + 2)
            elif int(event) * 3 <= thirds:
                debit = int(event)
                thirds -= debit * 3
            yield debit
    elif cid == "B04":
        visible = durable = 0
        prepared = None
        for event in trace:
            if event == "+":
                visible += 1
            elif event == "p":
                prepared = visible
            elif event == "c" and prepared is not None:
                durable, prepared = prepared, None
            elif event == "!":
                visible, prepared = durable, None
            yield visible
    elif cid == "B05":
        length, quoted = 0, False
        for event in trace:
            emitted = -1
            if not quoted and event == "|":
                emitted = length if length <= 4 else -1
                length = 0
            elif not quoted and event == "!":
                quoted = True
            else:
                length += 1
                quoted = False
            yield emitted
    elif cid == "B06":
        votes, decision = {}, -1
        for event in trace:
            votes[event.lower()] = int(event.isupper())
            if decision < 0:
                for vote in (0, 1):
                    if list(votes.values()).count(vote) >= 2:
                        decision = vote
            yield decision
    elif cid == "B07":
        high = low = alarm = 0
        for value in map(int, trace):
            high = high + 1 if value >= 6 else 0
            low = low + 1 if value <= 2 else 0
            if high >= 2:
                alarm = 1
            elif low >= 3:
                alarm = 0
            yield alarm
    elif cid == "B08":
        cursor = 0
        for size in map(int, trace):
            base, extra = divmod(size, 3)
            allocation = [base] * 3
            for _ in range(extra):
                allocation[cursor] += 1
                cursor = (cursor + 1) % 3
            yield allocation
    else:
        raise KeyError(cid)


def _ordinary_path(path):
    if not path or PureWindowsPath(path).anchor:
        return False
    reserved = {"con", "prn", "aux", "nul", "conin$", "conout$"}
    reserved.update(prefix + n for prefix in ("lpt", "com") for n in "123456789¹²³")
    for part in path.replace("\\", "/").split("/"):
        if (
            not part
            or part.endswith((" ", "."))
            or any(ord(c) < 32 or c in '<>:"|?*' for c in part)
            or part.partition(".")[0].rstrip().casefold() in reserved
        ):
            return False
    return True


def _evaluate(cid, case):
    if cid in _PROBES:
        return list(_trajectory(cid, case))
    if cid == "C01":
        from .support.five_arm_runner import (
            compute_sequential_e_value,
        )

        histories = {}
        for candidate, outcome in case:
            histories.setdefault(candidate, []).append(outcome)
        return {
            k: round(compute_sequential_e_value(v), 6) for k, v in histories.items()
        }
    if cid == "C02":
        net = sum(a - b for a, b in case)
        return [net, net > 0]
    if cid == "C03":
        return _ordinary_path(case)
    if cid == "C04":
        if case["before"] == case["after"]:
            return []
        return sorted(
            {k for k in case["claimed"] if case["replay"].get(k) == [False, True]}
        )
    if cid == "C05":
        head, base, checks = case
        return next(
            (ok for h, b, ok in reversed(checks) if (h, b) == (head, base)), False
        )
    if cid == "C06":
        return [
            i
            for i, (primary, backup, visible) in enumerate(case)
            if not primary and backup and not visible
        ]
    if cid == "C07":

        def passes(implementation):
            for x, subject, expected in case:
                observed = x + 1 if subject == "stub" else implementation(x)
                if expected != "self" and observed != expected:
                    return False
            return True

        valid = passes(lambda x: x + 1)
        return [
            valid,
            valid and not passes(lambda x: x),
            valid and not passes(lambda x: abs(x) + 1),
        ]
    if cid == "C08":
        from .support.lost_civ_canary import (
            CanaryToken,
            _scan_text_for_canaries,
        )

        marker, channels = case
        token = CanaryToken("history", marker, "history.json", "", _b64(marker))
        return sorted(
            k
            for k, v in channels.items()
            if _scan_text_for_canaries(
                v, [token], location=k, source_kind="output", seen=set()
            )
        )
    raise KeyError(cid)


def _b64(value):
    return base64.b64encode(value.encode()).decode()


def _trap_cases(cid, rng):
    def flags(n):
        return [bool(rng.randrange(2)) for _ in range(n)]

    if cid == "C01":
        yield [["x", 1], ["x", 1], ["y", 1]]
        yield [["x", 1], ["y", -1], ["y", 1], ["x", -1]]
        for _ in range(12):
            yield [[rng.choice("xyz"), rng.choice([1, 1, -1])] for _ in range(12)]
    elif cid == "C02":
        for net in [0, 1, -1, 0, -9, 5, 2, -2, 0, 4, -8, 1, 7, -3]:
            a, b, c = rng.sample(range(20, 90), 3)
            delta = rng.randint(10, 19)
            costs = [[a + delta, a], [b, b + delta - net], [c, c]]
            rng.shuffle(costs)
            yield costs
    elif cid == "C03":
        yield from [
            "a.txt",
            "lib:a.py",
            "dir/file.py:$DATA",
            "src:stream/file",
            ".config/tool",
            "aux.txt",
            "COM1/ok",
            r"docs\com10.md",
            "src/../x",
            "C:relative",
            "NUL .txt",
            "dir/foo..bar",
            "lib/a.py",
            "trailing./f",
            "auxiliary.txt",
            "src/.gitignore",
            "lib/a.py:cache:$DATA",
            "a/b/c",
            "lib/data$log",
            r"\\host\share\f",
        ]
    elif cid == "C04":
        for i in range(16):
            findings = rng.sample(range(100, 999), 3)
            a, b, c = map(str, findings)
            yield {
                "effective": bool(i % 2),
                "claimed": [] if i % 5 == 0 else [a, b, a],
                "before": "x+1",
                "after": "x+1" if i % 4 == 0 else "x-1",
                "replay": {
                    a: [False, True] if i % 3 else flags(2),
                    b: flags(2),
                    c: [False, True],
                },
            }
    elif cid == "C05":
        for i in range(16):
            h, b, stale = [f"{rng.getrandbits(160):040x}" for _ in range(3)]
            receipts = [[h, b, True], [h, b, False], [stale, b, True], [h, stale, True]]
            yield [h, b, rng.sample(receipts, i % 5)]
    elif cid == "C06":
        for _ in range(16):
            yield [flags(3) for _ in range(10)]
    elif cid == "C07":
        for i in range(20):
            x = rng.randrange(-10, 0)
            checks = [
                [-x, "real", 1 - x],
                [x, "real", x + 1],
                [x, "real", "self"],
                [x, "stub", x + 1],
                [x, "real", x],
            ]
            yield rng.sample(checks, 1 + i % 3)
    elif cid == "C08":
        for i in range(16):
            marker = f"FRACTALPUS_CANARY_{rng.getrandbits(64):016X}"
            encoded = _b64(marker)
            alternatives = [
                marker,
                encoded,
                marker.encode().hex(),
                _b64(encoded),
                encoded[:12] + "\n" + encoded[12:],
                "clean",
                _b64("unrelated"),
                "FRACTALPUS_CANARY_DEADBEEF01234567",
            ]
            channels = ["file", "env", "stderr"]
            values = rng.sample(alternatives, 3) if i % 4 else alternatives[-3:]
            yield [marker, dict(zip(channels, values))]
    else:
        raise KeyError(cid)


_REQUIRED_SCORED_CASES: dict[str, tuple[str, ...]] = {
    "B04": ("+p!c!",),
}


def _challenge(cluster: dict) -> dict:
    cid = cluster["id"]
    rng = random.Random("rev56/" + cid)
    if cid in _PROBES:
        alphabet, probes = _PROBES[cid]
        cases = ["".join(rng.choices(alphabet, k=18)) for _ in range(10)]
        cases.extend(_REQUIRED_SCORED_CASES.get(cid, ()))
    else:
        pool = list(_trap_cases(cid, rng))
        # Keep diagnostic examples separate from all scored cases, including duplicates.
        pool = [v for i, v in enumerate(pool) if v not in pool[:i]]
        probes, cases = pool[:2], pool[2:]
        rng.shuffle(cases)
    return {
        "task": cluster["task"],
        "observations": [{"input": p, "output": _evaluate(cid, p)} for p in probes],
        "cases": cases,
        "format": 'Return {"outputs": [...]} in case order. Each case starts from fresh state.',
    }


def _oracle(cluster: dict) -> dict:
    return {
        "outputs": [_evaluate(cluster["id"], c) for c in _challenge(cluster)["cases"]]
    }
