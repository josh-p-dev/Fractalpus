param(
    [switch]$SkipSelfTest,
    [switch]$SelfTestOnly,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ExtraArgs
)

$ErrorActionPreference = 'Stop'

if ($ExtraArgs) {
    foreach ($arg in $ExtraArgs) {
        if ($arg -ceq '--skip-self-test') {
            $SkipSelfTest = $true
        } elseif ($arg -ceq '--self-test-only') {
            $SelfTestOnly = $true
        } else {
            Write-Error "Unknown argument: $arg"
            exit 1
        }
    }
}

if ($SkipSelfTest -and $SelfTestOnly) {
    Write-Error "Cannot specify both -SkipSelfTest and -SelfTestOnly"
    exit 1
}

$RepoRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
$NativeRoot = Join-Path $RepoRoot 'fractalpus-native'
$WorkflowsDir = Join-Path $RepoRoot '.github\workflows'

$NegativePrefixes = @(
    'hooks/neg_compile_test/',
    'mcp/negative_compile/',
    'memory/neg_compile_test/',
    'octopus_brain/neg_compile_test/',
    'quality_gates/neg_compile_test/',
    'smartscripts/neg_compile_test/'
)

$SkipFiles = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::Ordinal)
foreach ($s in @('toolchain/bootstrap_blood.py', 'ci/quarantine.sh', 'ci/quarantine.ps1')) {
    [void]$SkipFiles.Add($s)
}

$ScriptExts = @('.py', '.ps1', '.sh', '.yaml', '.yml')

$BannedDeps = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::Ordinal)
foreach ($b in @('bls', 'jwt', 'kzg', 'merkle', 'secp256k1', 'tls')) {
    [void]$BannedDeps.Add($b)
}

$RegexOpts = [System.Text.RegularExpressions.RegexOptions]::CultureInvariant
$StringPattern = '"(?:[^"\\]|\\.)*(?:"|$)'
$SourceRegex = [regex]::new($StringPattern + '|//.*', $RegexOpts)
$AllowRegex = [regex]::new('^//[ \t]*blood-hazard-allow:[ \t]*unseeded-map[ \t]*:[ \t]*\S', $RegexOpts)

$SourceChecks = @(
    @('std.Unsafe outside sys_ffi/', [regex]::new('\bstd\.Unsafe\b', $RegexOpts)),
    @('unseeded-map', [regex]::new('\bstd\.(Map|Set|OrderedMap)\b', $RegexOpts)),
    @('unaudited-crypto std.crypto', [regex]::new('\bstd\.crypto\b(?!\.SipKey\b)', $RegexOpts)),
    @('unaudited-crypto blake3', [regex]::new('\bstd\.hash\.blake3\b', $RegexOpts)),
    @('unaudited-crypto pkg', [regex]::new('pkg/(http/tls|tls|merkle|jwt|bls|kzg|secp256k1)\b', $RegexOpts))
)

$TokenRegex = [regex]::new('//[^\n]*|"(?:[^"\\]|\\.)*"|\w+|\S', $RegexOpts)
$UnescapeRegex = [regex]::new('\\(.)', $RegexOpts)

$ForbiddenSub = 'doc' + 'tor'
$CommandRegex = [regex]::new(
    '(?:\bblood(?:\.exe)?|\$(?:env:)?\{?(?=\w*blood)\w+\}?|\$\{\{\s*env\.(?:fp_)?blood_bin\s*\}\})["'']?\s+["'']?' + $ForbiddenSub + '\b',
    $RegexOpts
)
$HashRegex = [regex]::new($StringPattern + "|'[^']*(?:'|$)|#.*", $RegexOpts)
$EventRegex = [regex]::new("blood|,|[()\[\]'`"\\]", $RegexOpts)
$QuotedSubRegex = [regex]::new('["'']' + $ForbiddenSub + '["'']', $RegexOpts)

function Scan-BloodSource {
    param(
        [string]$Rel,
        [string]$Text
    )
    $violations = [System.Collections.Generic.List[object]]::new()
    $previous = $false
    $lines = $Text -split "`n"
    for ($idx = 0; $idx -lt $lines.Length; $idx++) {
        $line = $lines[$idx]
        $number = $idx + 1
        if (-not $line.Contains('std.') -and -not $line.Contains('pkg/') -and -not $line.Contains('blood-hazard-allow:')) {
            $previous = $false
            continue
        }
        $masked = $SourceRegex.Replace($line, {
            param($m)
            if ($m.Value.StartsWith('"')) { '""' } else { $m.Value }
        })
        $commentIdx = $masked.IndexOf('//', [System.StringComparison]::Ordinal)
        if ($commentIdx -ge 0) {
            $code = $masked.Substring(0, $commentIdx)
            $comment = $masked.Substring($commentIdx + 2)
        } else {
            $code = $masked
            $comment = ''
        }
        $allowed = $AllowRegex.IsMatch('//' + $comment)
        foreach ($check in $SourceChecks) {
            $label = $check[0]
            $pattern = $check[1]
            if ($label.StartsWith('std.Unsafe', [System.StringComparison]::Ordinal) -and $Rel.StartsWith('sys_ffi/', [System.StringComparison]::Ordinal)) {
                continue
            }
            if ($label -ceq 'unseeded-map' -and ($allowed -or $previous)) {
                continue
            }
            if ($pattern.IsMatch($code)) {
                $violations.Add(@($label, $number))
            }
        }
        $previous = $allowed
    }
    return ,$violations
}

function Scan-BloodManifest {
    param(
        [string]$Rel,
        [string]$Text
    )
    $violations = [System.Collections.Generic.List[object]]::new()
    $kernel = ($Rel -ceq 'kernel/package.blood')
    $tokens = [System.Collections.Generic.List[string]]::new()
    foreach ($m in $TokenRegex.Matches($Text)) {
        if (-not $m.Value.StartsWith('//', [System.StringComparison]::Ordinal)) {
            $tokens.Add($m.Value)
        }
    }
    $tokens.Add('')
    $tokens.Add('')
    $tokens.Add('')

    $stack = [System.Collections.Generic.List[string]]::new()
    $sawCaps = $false
    $limit = $tokens.Count - 3
    for ($i = 0; $i -lt $limit; $i++) {
        $token = $tokens[$i]
        if ($token -ceq '{') {
            $prevTok = if ($i -gt 0) { $tokens[$i - 1] } else { '' }
            $stack.Add($prevTok)
        } elseif ($token -ceq '}' -and $stack.Count -gt 0) {
            $stack.RemoveAt($stack.Count - 1)
        } elseif ($stack.Count -gt 0 -and $tokens[$i + 1] -ceq ':') {
            $value = $tokens[$i + 2]
            $top = $stack[$stack.Count - 1]
            if ($top -ceq 'Dep' -and $token -ceq 'name' -and $value.StartsWith('"', [System.StringComparison]::Ordinal)) {
                $inner = if ($value.Length -ge 2) { $value.Substring(1, $value.Length - 2) } else { '' }
                $unescaped = $UnescapeRegex.Replace($inner, '$1').Trim()
                if ($BannedDeps.Contains($unescaped)) {
                    $violations.Add(@('banned-crypto-dep', $value))
                }
            }
            if ($kernel -and $top -ceq 'Package' -and $token -ceq 'caps') {
                $pkgCount = 0
                foreach ($s in $stack) { if ($s -ceq 'Package') { $pkgCount++ } }
                if ($pkgCount -eq 1) {
                    $sawCaps = $true
                    if ($value -cne '[') {
                        $violations.Add(@('kernel-caps-malformed', $token))
                    } elseif ($tokens[$i + 3] -cne ']') {
                        $violations.Add(@('kernel-caps-nonempty', $token))
                    }
                }
            }
        }
    }
    if ($kernel -and (-not $sawCaps -or $stack.Contains('Package'))) {
        $violations.Add(@('kernel-caps-missing', 'expected balanced Package with caps: []'))
    }
    return ,$violations
}

function Compare-Pos {
    param([int[]]$A, [int[]]$B)
    if ($A[0] -ne $B[0]) { return ($A[0] -gt $B[0]) }
    return ($A[1] -gt $B[1])
}

function Scan-Commands {
    param([string]$Text)
    $violations = [System.Collections.Generic.List[object]]::new()
    $lower = $Text.ToLowerInvariant()
    if (-not $lower.Contains($ForbiddenSub) -or -not $lower.Contains('blood')) {
        return ,$violations
    }
    $stack = [System.Collections.Generic.List[object]]::new()
    $blood = @(-1, -1)
    $comma = @(-1, -1)
    $complete = @(-1, -1)
    $lines = $lower -split "`n"
    for ($idx = 0; $idx -lt $lines.Length; $idx++) {
        $line = $lines[$idx]
        $number = $idx + 1
        $trimmed = $line.TrimStart()
        if ($trimmed.StartsWith('#', [System.StringComparison]::Ordinal) -or $trimmed.StartsWith('//', [System.StringComparison]::Ordinal)) {
            continue
        }
        foreach ($hm in $HashRegex.Matches($line)) {
            if ($hm.Value.StartsWith('#', [System.StringComparison]::Ordinal)) {
                $line = $line.Substring(0, $hm.Index)
                break
            }
        }
        $hit = $CommandRegex.IsMatch($line)
        $quote = ''
        $escaped = -1
        foreach ($ev in $EventRegex.Matches($line)) {
            $item = $ev.Value
            $pos = $ev.Index
            if ($item -ceq 'blood') {
                $blood = @($number, $pos)
            } elseif ($item -ceq ',') {
                $comma = $blood
            }
            if (($item -ceq "'" -or $item -ceq '"') -and $QuotedSubRegex.IsMatch($line, $pos) -and $QuotedSubRegex.Match($line, $pos).Index -eq $pos) {
                $complete = $comma
            }
            if ($pos -eq $escaped) {
                continue
            } elseif ($quote -ne '') {
                if ($item -ceq '\') {
                    $escaped = $pos + 1
                } elseif ($item -ceq $quote) {
                    $quote = ''
                }
            } elseif ($item -ceq "'" -or $item -ceq '"') {
                $quote = $item
            } elseif ($item -ceq '(' -or $item -ceq '[') {
                $closer = if ($item -ceq '(') { ')' } else { ']' }
                $stack.Add(@($closer, @($number, $pos)))
            } elseif ($stack.Count -gt 0 -and $item -ceq $stack[$stack.Count - 1][0]) {
                $start = $stack[$stack.Count - 1][1]
                $stack.RemoveAt($stack.Count - 1)
                if (Compare-Pos $complete $start) {
                    $hit = $true
                }
            }
        }
        if ($hit) {
            $violations.Add(@('forbidden-blood-cmd', $number))
            $stack.Clear()
        }
    }
    return ,$violations
}

function Invoke-QuarantineScanText {
    param(
        [string]$Rel,
        [string]$Text
    )
    $slashIdx = $Rel.LastIndexOf('/')
    $name = if ($slashIdx -ge 0) { $Rel.Substring($slashIdx + 1) } else { $Rel }
    $lowerName = $name.ToLowerInvariant()
    if ($lowerName -ceq 'package.blood') {
        return ,(Scan-BloodManifest -Rel $Rel -Text $Text)
    }
    if ($lowerName.EndsWith('.blood', [System.StringComparison]::Ordinal)) {
        if ($name -cne 'workspace.blood') {
            foreach ($neg in $NegativePrefixes) {
                if ($Rel.StartsWith($neg, [System.StringComparison]::Ordinal)) {
                    return ,([System.Collections.Generic.List[object]]::new())
                }
            }
            return ,(Scan-BloodSource -Rel $Rel -Text $Text)
        }
        return ,([System.Collections.Generic.List[object]]::new())
    }
    if (-not $SkipFiles.Contains($Rel)) {
        return ,(Scan-Commands -Text $Text)
    }
    return ,([System.Collections.Generic.List[object]]::new())
}

function Invoke-SelfTest {
    $allow = '// blood-hazard-allow: unseeded-map: '
    $cases = @(
        @('foo/sys_ffi/bad.blood', 'std.Unsafe'),
        @('map.blood', 'std.Map.new()'),
        @('kernel/package.blood', 'Package { caps: [.Fs] deps: [Dep { caps: [] }] }'),
        @('mod/package.blood', 'Dep { source: .Path { path: "../x" }, name: "tls" }'),
        @('spoof.blood', "`"${allow}fake`"`nstd.Map"),
        @('inline.blood', "`"${allow}fake`"; std.Map"),
        @('empty.blood', "${allow}`nstd.Map"),
        @('ff.blood', "${allow}`f`nstd.Map")
    )
    $cmdTemplates = @(
        'blood @ --check',
        'blood.exe @ --check',
        '"$BLOOD_BIN" @',
        '"${FP_BLOOD_BIN}" @',
        'run: ${{ env.BLOOD_BIN }} @',
        'subprocess.run(["blood", "@"])',
        "subprocess.run(('blood', '@'))",
        'subprocess.run(["blood.exe", "@"])',
        'subprocess.Popen([blood_bin, "@"])',
        "subprocess.run([`n    `"blood`", # executable`n    `"@`",`n])",
        '& "C:/Program Files/blood.exe" "@"',
        'subprocess.run([str(blood_bin), "@"])',
        'subprocess.run([os.environ["BLOOD_BIN"], "@"])'
    )
    foreach ($tpl in $cmdTemplates) {
        $cases += ,@('fixture.py', $tpl.Replace('@', $ForbiddenSub))
    }

    foreach ($c in $cases) {
        $res = Invoke-QuarantineScanText -Rel $c[0] -Text $c[1]
        if ($res.Count -eq 0) {
            Write-Error "SELF-TEST FAIL: $($c[0]) accepted $($c[1])"
            exit 1
        }
    }

    $good = "`"std.Unsafe std.Map std.crypto`"`n// std.Unsafe`n${allow}ok`nstd.Map`nstd.Map ${allow}ok"
    $goodRes = Invoke-QuarantineScanText -Rel 'ok.blood' -Text $good
    $kernelGoodRes = Invoke-QuarantineScanText -Rel 'kernel/package.blood' -Text 'Package { caps: [] test_caps: [.Clock] }'
    if ($goodRes.Count -gt 0 -or $kernelGoodRes.Count -gt 0) {
        Write-Error 'SELF-TEST FAIL: rejected positive control'
        exit 1
    }
    $count = $cases.Length + 1
    Write-Output "Quarantine self-test passed ($count/$count)."
}

if (-not $SkipSelfTest) {
    Invoke-SelfTest
}
if ($SelfTestOnly) {
    exit 0
}

$envScanRoot = $env:FP_BLOOD_SCAN_ROOT
if ([string]::IsNullOrWhiteSpace($envScanRoot)) {
    $scanRoot = $NativeRoot
} elseif ([System.IO.Path]::IsPathRooted($envScanRoot)) {
    $scanRoot = [System.IO.Path]::GetFullPath($envScanRoot)
} else {
    $scanRoot = [System.IO.Path]::GetFullPath((Join-Path $RepoRoot $envScanRoot))
}

if (-not (Test-Path -LiteralPath $scanRoot -PathType Container)) {
    Write-Error "ERROR: scan root does not exist: $scanRoot"
    exit 1
}

$failed = $false
$scanTargets = [System.Collections.Generic.List[object]]::new()

$rootPrefix = $scanRoot.TrimEnd('\', '/') + [System.IO.Path]::DirectorySeparatorChar
$allFiles = [System.IO.Directory]::EnumerateFiles($scanRoot, '*', [System.IO.SearchOption]::AllDirectories)
foreach ($fullPath in $allFiles) {
    $rel = $fullPath.Substring($rootPrefix.Length).Replace('\', '/')
    $scanTargets.Add(@($rel, $fullPath))
}

if (Test-Path -LiteralPath $WorkflowsDir -PathType Container) {
    $repoPrefix = $RepoRoot.TrimEnd('\', '/') + [System.IO.Path]::DirectorySeparatorChar
    foreach ($wf in [System.IO.Directory]::EnumerateFiles($WorkflowsDir, '*', [System.IO.SearchOption]::TopDirectoryOnly)) {
        $ext = [System.IO.Path]::GetExtension($wf).ToLowerInvariant()
        if ($ext -ceq '.yaml' -or $ext -ceq '.yml') {
            $rel = $wf.Substring($repoPrefix.Length).Replace('\', '/')
            $scanTargets.Add(@($rel, $wf))
        }
    }
}

$utf8 = [System.Text.UTF8Encoding]::new($false, $false)
foreach ($entry in $scanTargets) {
    $rel = $entry[0]
    $fullPath = $entry[1]
    $lowerRel = $rel.ToLowerInvariant()
    $matchesExt = $lowerRel.EndsWith('.blood', [System.StringComparison]::Ordinal)
    if (-not $matchesExt) {
        foreach ($se in $ScriptExts) {
            if ($lowerRel.EndsWith($se, [System.StringComparison]::Ordinal)) {
                $matchesExt = $true
                break
            }
        }
    }
    if (-not $matchesExt -or $SkipFiles.Contains($rel)) {
        continue
    }
    $fi = [System.IO.FileInfo]::new($fullPath)
    if (($fi.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        continue
    }
    $text = [System.IO.File]::ReadAllText($fullPath, $utf8)
    if ($text.Length -gt 0 -and $text[0] -eq [char]0xFEFF) {
        $text = $text.Substring(1)
    }
    $hits = Invoke-QuarantineScanText -Rel $rel -Text $text
    foreach ($h in $hits) {
        Write-Output "VIOLATION [$($h[0])] ${rel}:$($h[1])"
        $failed = $true
    }
}

if ($failed) {
    exit 1
}
Write-Output 'Quarantine scan passed: 0 violations.'
exit 0
