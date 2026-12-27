#!/usr/bin/env bash
""":"
# Bash and PowerShell both run this file as Python to keep one rule set.
set -eu
python=python3
command -v python3 >/dev/null || python=python
exec "$python" -I "$0" --bash-root "${FP_BLOOD_SCAN_ROOT:-fractalpus-native}" "$@"
":"""
import argparse
import os
from pathlib import Path
import re
import subprocess
import sys

REPO = Path(__file__).resolve().parents[2]
NATIVE = REPO / "fractalpus-native"
WORKFLOWS = REPO / ".github/workflows"
NEGATIVE = (
    "hooks/neg_compile_test/", "mcp/negative_compile/", "memory/neg_compile_test/",
    "octopus_brain/neg_compile_test/", "quality_gates/neg_compile_test/",
    "smartscripts/neg_compile_test/",
)
SKIP = {"toolchain/bootstrap_blood.py", "ci/quarantine.sh", "ci/quarantine.ps1"}
SCRIPTS = (".py", ".ps1", ".sh", ".yaml", ".yml")
BANNED = {"bls", "jwt", "kzg", "merkle", "secp256k1", "tls"}

# Match strings first so comment markers inside them cannot grant exemptions.
STRING = r'"(?:[^"\\]|\\.)*(?:"|$)'
SOURCE = re.compile(STRING + r'|//.*')
ALLOW = re.compile(r'//[ \t]*blood-hazard-allow:[ \t]*unseeded-map[ \t]*:[ \t]*\S')
RULES = {
    "std.Unsafe outside sys_ffi/": r'\bstd\.Unsafe\b',
    "unseeded-map": r'\bstd\.(Map|Set|OrderedMap)\b',
    "unaudited-crypto std.crypto": r'\bstd\.crypto\b(?!\.SipKey\b)',
    "unaudited-crypto blake3": r'\bstd\.hash\.blake3\b',
    "unaudited-crypto pkg": r'pkg/(http/tls|tls|merkle|jwt|bls|kzg|secp256k1)\b',
}
CHECKS = [(label, re.compile(pattern, re.ASCII)) for label, pattern in RULES.items()]


def source(rel, text):
    previous = False
    for number, line in enumerate(text.split('\n'), 1):
        if 'std.' not in line and 'pkg/' not in line and 'blood-hazard-allow:' not in line:
            previous = False
            continue
        code, _, comment = SOURCE.sub(
            lambda m: '""' if m[0].startswith('"') else m[0], line
        ).partition('//')
        allowed = bool(ALLOW.match('//' + comment))
        for label, pattern in CHECKS:
            if label.startswith('std.Unsafe') and rel.startswith('sys_ffi/'):
                continue
            if label == 'unseeded-map' and (allowed or previous):
                continue
            if pattern.search(code):
                yield label, number
        previous = allowed


TOKEN = re.compile(r'//[^\n]*|"(?:[^"\\]|\\.)*"|\w+|\S', re.ASCII)


def manifest(rel, text):
    kernel = rel == 'kernel/package.blood'
    tokens = [m[0] for m in TOKEN.finditer(text) if not m[0].startswith('//')]
    tokens.extend(['', '', ''])  # safe lookahead for truncated fields
    stack = []
    saw_caps = False
    for i, token in enumerate(tokens):
        if token == '{':
            stack.append(tokens[i - 1])
        elif token == '}' and stack:
            stack.pop()
        elif stack and tokens[i + 1] == ':':
            value = tokens[i + 2]
            if stack[-1] == 'Dep' and token == 'name' and value.startswith('"'):
                if re.sub(r'\\(.)', r'\1', value[1:-1]).strip() in BANNED:
                    yield 'banned-crypto-dep', value
            if kernel and stack[-1] == 'Package' and stack.count('Package') == 1 and token == 'caps':
                saw_caps = True
                if value != '[':
                    yield 'kernel-caps-malformed', token
                elif tokens[i + 3] != ']':
                    yield 'kernel-caps-nonempty', token
    if kernel and (not saw_caps or 'Package' in stack):
        yield 'kernel-caps-missing', 'expected balanced Package with caps: []'


SUB = 'doc' + 'tor'
COMMAND = re.compile(
    # Check containment once, then consume the variable as a single word.
    r"""(?:\bblood(?:\.exe)?|\$(?:env:)?\{?(?=\w*blood)\w+\}?|\$\{\{\s*env\.(?:fp_)?blood_bin\s*\}\})"""
    r"""["']?\s+["']?""" + SUB + r'\b', re.ASCII
)
HASH = re.compile(STRING + r"|'[^']*(?:'|$)|#.*")
EVENT = re.compile(r"""blood|,|[()[\]'"\\]""")
QUOTED_SUB = re.compile(r"""["']""" + SUB + r"""["']""")


def commands(text):
    text = text.lower()
    if SUB not in text or 'blood' not in text:
        return
    # Track the latest ordered blood, comma, quoted subcommand sequence.
    # A matching close only needs to check that it began inside that list.
    stack = []
    blood = comma = complete = (-1, -1)
    for number, line in enumerate(text.split('\n'), 1):
        if line.lstrip().startswith(('#', '//')):
            continue
        for match in HASH.finditer(line):
            if match[0].startswith('#'):
                line = line[:match.start()]
                break
        hit = bool(COMMAND.search(line))
        # Keep multiline lists open, but don't carry a YAML apostrophe into later lines.
        quote = ''
        escaped = -1
        for event in EVENT.finditer(line):
            item = event[0]
            pos = event.start()
            if item == 'blood':
                blood = (number, pos)
            elif item == ',':
                comma = blood
            if item in "'\"" and QUOTED_SUB.match(line, pos):
                complete = comma
            if pos == escaped:
                continue
            elif quote:
                if item == '\\':
                    escaped = pos + 1
                elif item == quote:
                    quote = ''
            elif item in "'\"":
                quote = item
            elif item in '([':
                stack.append((')' if item == '(' else ']', (number, pos)))
            elif stack and item == stack[-1][0]:
                _, start = stack.pop()
                if complete > start:
                    hit = True
        if hit:
            yield 'forbidden-blood-cmd', number
            stack.clear()


def scan(rel, text):
    name = rel.rsplit('/', 1)[-1]
    if name.lower() == 'package.blood':
        yield from manifest(rel, text)
    elif name.lower().endswith('.blood'):
        if name != 'workspace.blood' and not rel.startswith(NEGATIVE):
            yield from source(rel, text)
    elif rel not in SKIP:
        yield from commands(text)


def files(root):
    if not root.is_dir():
        raise SystemExit(f'ERROR: scan root does not exist: {root}')
    # On Windows, walk the live tree directly to avoid Git process and index overhead.
    if os.name != 'nt' and root == NATIVE and (REPO / '.git').exists():
        # Include untracked and ignored fixtures, and read live working-tree contents.
        paths = subprocess.check_output(
            ['git', 'ls-files', '-z', '--cached', '--others', '--',
             NATIVE.name, '.github/workflows'], cwd=REPO
        )
        for raw in paths.split(b'\0'):
            rel = raw.decode('utf-8', 'surrogateescape')
            if rel.startswith(NATIVE.name + '/'):
                yield rel.split('/', 1)[1], REPO / rel
            elif rel.count('/') == 2 and rel.lower().endswith(('.yaml', '.yml')):
                yield rel, REPO / rel
    else:
        # Also supports standalone fixtures and exported trees without a Git index.
        def fail(error):
            raise error

        for directory, _, names in os.walk(root, onerror=fail):
            for name in names:
                path = Path(directory) / name
                yield path.relative_to(root).as_posix(), path
        if WORKFLOWS.is_dir():
            for path in WORKFLOWS.iterdir():
                if path.suffix.lower() in ('.yaml', '.yml'):
                    yield path.relative_to(REPO).as_posix(), path



def self_test():
    allow = '// blood-hazard-allow: unseeded-map: '
    cases = [
        ('foo/sys_ffi/bad.blood', 'std.Unsafe'),
        ('map.blood', 'std.Map.new()'),
        ('kernel/package.blood', 'Package { caps: [.Fs] deps: [Dep { caps: [] }] }'),
        ('mod/package.blood', 'Dep { source: .Path { path: "../x" }, name: "tls" }'),
        ('spoof.blood', f'"{allow}fake"\nstd.Map'),
        ('inline.blood', f'"{allow}fake"; std.Map'),
        ('empty.blood', allow + '\nstd.Map'),
        ('ff.blood', allow + '\f\nstd.Map'),
    ]
    for command in (
        "blood @ --check",
        "blood.exe @ --check",
        "\"$BLOOD_BIN\" @",
        "\"${FP_BLOOD_BIN}\" @",
        "run: ${{ env.BLOOD_BIN }} @",
        "subprocess.run([\"blood\", \"@\"])",
        "subprocess.run(('blood', '@'))",
        "subprocess.run([\"blood.exe\", \"@\"])",
        "subprocess.Popen([blood_bin, \"@\"])",
        "subprocess.run([\n    \"blood\", # executable\n    \"@\",\n])",
        "& \"C:/Program Files/blood.exe\" \"@\"",
        "subprocess.run([str(blood_bin), \"@\"])",
        "subprocess.run([os.environ[\"BLOOD_BIN\"], \"@\"])",
    ):
        cases.append(('fixture.py', command.replace('@', SUB)))
    for rel, body in cases:
        if not list(scan(rel, body)):
            raise SystemExit(f'SELF-TEST FAIL: {rel} accepted {body!r}')
    good = f'"std.Unsafe std.Map std.crypto"\n// std.Unsafe\n{allow}ok\nstd.Map\nstd.Map {allow}ok'
    if list(scan('ok.blood', good)) or list(scan('kernel/package.blood', 'Package { caps: [] test_caps: [.Clock] }')):
        raise SystemExit('SELF-TEST FAIL: rejected positive control')
    count = len(cases) + 1
    print(f'Quarantine self-test passed ({count}/{count}).')


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument('--bash-root')
    parser.add_argument('--skip-self-test', action='store_true')
    parser.add_argument('--self-test-only', action='store_true')
    args = parser.parse_args()
    if not args.skip_self_test:
        self_test()
    if args.self_test_only:
        return 0
    root = REPO / args.bash_root if args.bash_root else Path(os.getenv('FP_BLOOD_SCAN_ROOT') or NATIVE)
    failed = False
    for rel, path in files(root.resolve()):
        if not rel.lower().endswith(SCRIPTS + ('.blood',)) or rel in SKIP:
            continue
        if path.is_symlink() or not path.is_file():
            continue
        for label, location in scan(rel, path.read_text(encoding='utf-8-sig', errors='replace')):
            print(f'VIOLATION [{label}] {rel}:{location}')
            failed = True
    if failed:
        return 1
    print('Quarantine scan passed: 0 violations.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
