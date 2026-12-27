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
            throw "Unknown argument: $arg"
        }
    }
}

if ($SkipSelfTest -and $SelfTestOnly) {
    throw "Cannot specify both -SkipSelfTest and -SelfTestOnly"
}

$NegCompileAllowedRoots = @(
    'hooks/neg_compile_test/',
    'mcp/negative_compile/',
    'memory/neg_compile_test/',
    'octopus_brain/neg_compile_test/',
    'quality_gates/neg_compile_test/',
    'smartscripts/neg_compile_test/'
)
$UnsafeAllowedRoot = 'sys_ffi/'

function Get-RelativeUnixPath {
    param(
        [string]$BasePath,
        [string]$FullPath
    )
    $baseFull = [System.IO.Path]::GetFullPath($BasePath).TrimEnd('\', '/')
    $targetFull = [System.IO.Path]::GetFullPath($FullPath)
    if (-not $targetFull.StartsWith($baseFull, [System.StringComparison]::OrdinalIgnoreCase)) {
        return ($targetFull -replace '\\', '/')
    }
    $rel = $targetFull.Substring($baseFull.Length).TrimStart('\', '/')
    return ($rel -replace '\\', '/')
}

function Test-InAnyExactRoot {
    param(
        [string]$RelUnixPath,
        [string[]]$Roots
    )
    foreach ($r in $Roots) {
        if ($RelUnixPath.StartsWith($r, [System.StringComparison]::Ordinal)) {
            return $true
        }
    }
    return $false
}

function Remove-LineCommentsAndStrings {
    param(
        [string]$Line
    )
    $sb = New-Object System.Text.StringBuilder
    $inStr = $false
    $escaped = $false
    $len = $Line.Length
    for ($i = 0; $i -lt $len; $i++) {
        $ch = $Line[$i]
        if ($inStr) {
            if ($escaped) {
                $escaped = $false
                continue
            }
            if ($ch -eq '\') {
                $escaped = $true
                continue
            }
            if ($ch -eq '"') {
                $inStr = $false
                [void]$sb.Append('"')
            }
            continue
        }
        if ($ch -eq '/' -and ($i + 1) -lt $len -and $Line[$i + 1] -eq '/') {
            break
        }
        if ($ch -eq '"') {
            $inStr = $true
            [void]$sb.Append('"')
            continue
        }
        [void]$sb.Append($ch)
    }
    return $sb.ToString()
}

function Remove-LineCommentsPreserveStrings {
    param(
        [string]$Content
    )
    $sb = New-Object System.Text.StringBuilder
    $inStr = $false
    $escaped = $false
    $inComment = $false
    $len = $Content.Length
    for ($i = 0; $i -lt $len; $i++) {
        $ch = $Content[$i]
        if ($inComment) {
            if ($ch -eq "`n") {
                $inComment = $false
                [void]$sb.Append($ch)
            }
            continue
        }
        if ($inStr) {
            [void]$sb.Append($ch)
            if ($escaped) {
                $escaped = $false
                continue
            }
            if ($ch -eq '\') {
                $escaped = $true
                continue
            }
            if ($ch -eq '"') {
                $inStr = $false
            }
            continue
        }
        if ($ch -eq '/' -and ($i + 1) -lt $len -and $Content[$i + 1] -eq '/') {
            $inComment = $true
            $i++
            continue
        }
        if ($ch -eq '"') {
            $inStr = $true
            [void]$sb.Append($ch)
            continue
        }
        [void]$sb.Append($ch)
    }
    return $sb.ToString()
}

function Get-BalancedBlock {
    param(
        [string]$Text,
        [int]$OpenBraceIndex
    )
    $depth = 0
    $inStr = $false
    $escaped = $false
    $len = $Text.Length
    for ($i = $OpenBraceIndex; $i -lt $len; $i++) {
        $ch = $Text[$i]
        if ($inStr) {
            if ($escaped) {
                $escaped = $false
                continue
            }
            if ($ch -eq '\') {
                $escaped = $true
                continue
            }
            if ($ch -eq '"') {
                $inStr = $false
            }
            continue
        }
        if ($ch -eq '"') {
            $inStr = $true
            continue
        }
        if ($ch -eq '{') {
            $depth++
        } elseif ($ch -eq '}') {
            $depth--
            if ($depth -eq 0) {
                return $Text.Substring($OpenBraceIndex + 1, $i - $OpenBraceIndex - 1)
            }
        }
    }
    return $null
}

function Get-DepthOneText {
    param(
        [string]$BlockBody,
        [bool]$KeepStrings
    )
    $sb = New-Object System.Text.StringBuilder
    $depth = 0
    $inStr = $false
    $escaped = $false
    $len = $BlockBody.Length
    for ($i = 0; $i -lt $len; $i++) {
        $ch = $BlockBody[$i]
        if ($inStr) {
            if ($depth -eq 0 -and $KeepStrings) {
                [void]$sb.Append($ch)
            }
            if ($escaped) {
                $escaped = $false
                continue
            }
            if ($ch -eq '\') {
                $escaped = $true
                continue
            }
            if ($ch -eq '"') {
                $inStr = $false
            }
            continue
        }
        if ($ch -eq '"') {
            $inStr = $true
            if ($depth -eq 0 -and $KeepStrings) {
                [void]$sb.Append($ch)
            }
            continue
        }
        if ($ch -eq '{') {
            $depth++
            continue
        }
        if ($ch -eq '}') {
            if ($depth -gt 0) {
                $depth--
            }
            continue
        }
        if ($depth -eq 0) {
            [void]$sb.Append($ch)
        }
    }
    return $sb.ToString()
}

function Get-BloodLineComment {
    param(
        [string]$Line
    )
    $inStr = $false
    $escaped = $false
    $len = $Line.Length
    for ($i = 0; $i -lt $len; $i++) {
        $ch = $Line[$i]
        if ($inStr) {
            if ($escaped) {
                $escaped = $false
                continue
            }
            if ($ch -eq '\') {
                $escaped = $true
                continue
            }
            if ($ch -eq '"') {
                $inStr = $false
            }
            continue
        }
        if ($ch -eq '/' -and ($i + 1) -lt $len -and $Line[$i + 1] -eq '/') {
            return $Line.Substring($i)
        }
        if ($ch -eq '"') {
            $inStr = $true
        }
    }
    return ''
}

function Remove-ScriptLineComment {
    param(
        [string]$Line
    )
    $sb = New-Object System.Text.StringBuilder
    $inSingle = $false
    $inDouble = $false
    $escaped = $false
    $len = $Line.Length
    for ($i = 0; $i -lt $len; $i++) {
        $ch = $Line[$i]
        if ($inSingle) {
            [void]$sb.Append($ch)
            if ($ch -eq "'") {
                $inSingle = $false
            }
            continue
        }
        if ($inDouble) {
            [void]$sb.Append($ch)
            if ($escaped) {
                $escaped = $false
                continue
            }
            if ($ch -eq '\') {
                $escaped = $true
                continue
            }
            if ($ch -eq '"') {
                $inDouble = $false
            }
            continue
        }
        if ($ch -eq "'") {
            $inSingle = $true
            [void]$sb.Append($ch)
            continue
        }
        if ($ch -eq '"') {
            $inDouble = $true
            [void]$sb.Append($ch)
            continue
        }
        if ($ch -eq '#') {
            break
        }
        [void]$sb.Append($ch)
    }
    return $sb.ToString()
}

function Get-SourceViolations {
    param(
        [string]$ScanRoot
    )
    $violations = New-Object System.Collections.Generic.List[string]
    $files = Get-ChildItem -LiteralPath $ScanRoot -Recurse -Force -File -Filter '*.blood'
    # Unified comment-aware grammar: only real // line comments outside string literals
    $hazardAllowRe = '^//[ \t]*blood-hazard-allow:[ \t]*unseeded-map[ \t]*:[ \t]*\S'

    foreach ($file in $files) {
        if ($file.Name -ceq 'package.blood' -or $file.Name -ceq 'workspace.blood') {
            continue
        }
        $rel = Get-RelativeUnixPath -BasePath $ScanRoot -FullPath $file.FullName
        if (Test-InAnyExactRoot -RelUnixPath $rel -Roots $NegCompileAllowedRoots) {
            continue
        }
        $allowUnsafe = $rel.StartsWith($UnsafeAllowedRoot, [System.StringComparison]::Ordinal)
        $lines = [System.IO.File]::ReadAllLines($file.FullName, [System.Text.Encoding]::UTF8)
        $prevComment = ''
        for ($idx = 0; $idx -lt $lines.Length; $idx++) {
            $rawLine = $lines[$idx]
            # All hazard checks below require one of these literal prefixes.
            # Keep annotations in the scan, and expire them on intervening lines.
            if ($rawLine -cnotmatch 'std\.(Unsafe|Map|Set|OrderedMap|crypto|hash\.blake3)|pkg/|blood-hazard-allow:') {
                $prevComment = ''
                continue
            }
            $lineNo = $idx + 1
            $code = Remove-LineCommentsAndStrings -Line $rawLine
            $comment = Get-BloodLineComment -Line $rawLine

            if (-not $allowUnsafe -and ($code -cmatch '\bstd\.Unsafe\b')) {
                $violations.Add("${rel}:${lineNo}: forbidden std.Unsafe outside exact sys_ffi/")
            }

            if ($code -cmatch '\bstd\.(Map|Set|OrderedMap)\b') {
                $hasAllow = ($comment -cmatch $hazardAllowRe) -or ($prevComment -cmatch $hazardAllowRe)
                if (-not $hasAllow) {
                    $violations.Add("${rel}:${lineNo}: unseeded std.Map/Set/OrderedMap without blood-hazard-allow reason")
                }
            }

            $codeNoSipKey = $code -creplace '\bstd\.crypto\.SipKey\b', ''
            if ($codeNoSipKey -cmatch '\bstd\.crypto\b') {
                $violations.Add("${rel}:${lineNo}: unaudited std.crypto import")
            }
            if ($code -cmatch '\bstd\.hash\.blake3\b') {
                $violations.Add("${rel}:${lineNo}: unaudited std.hash.blake3 import")
            }
            if ($code -cmatch 'pkg/(?:http/tls|tls|merkle|jwt|bls|kzg|secp256k1)\b') {
                $violations.Add("${rel}:${lineNo}: unaudited crypto package import")
            }

            $prevComment = $comment
        }
    }
    return $violations
}

function Get-ManifestViolations {
    param(
        [string]$ScanRoot
    )
    $violations = New-Object System.Collections.Generic.List[string]
    $manifests = Get-ChildItem -LiteralPath $ScanRoot -Recurse -Force -File -Filter 'package.blood'

    foreach ($mf in $manifests) {
        $rel = Get-RelativeUnixPath -BasePath $ScanRoot -FullPath $mf.FullName
        $rawText = [System.IO.File]::ReadAllText($mf.FullName, [System.Text.Encoding]::UTF8)
        $cleanText = Remove-LineCommentsPreserveStrings -Content $rawText

        if ($rel -ceq 'kernel/package.blood') {
            $pkgMatch = [regex]::Match($cleanText, '\bPackage\s*\{')
            if (-not $pkgMatch.Success) {
                $violations.Add("${rel}: missing Package { ... } block")
            } else {
                $openIdx = $cleanText.IndexOf('{', $pkgMatch.Index)
                $pkgBody = Get-BalancedBlock -Text $cleanText -OpenBraceIndex $openIdx
                if ($null -eq $pkgBody) {
                    $violations.Add("${rel}: unbalanced Package { ... } block")
                } else {
                    $depth1 = Get-DepthOneText -BlockBody $pkgBody -KeepStrings $false
                    $capsMatches = [regex]::Matches($depth1, '\bcaps\s*:\s*\[([^\]]*)\]')
                    if ($capsMatches.Count -eq 0) {
                        $violations.Add("${rel}: missing top-level depth-1 caps: [] field")
                    } else {
                        foreach ($cm in $capsMatches) {
                            $inner = $cm.Groups[1].Value.Trim()
                            if ($inner.Length -ne 0) {
                                $violations.Add("${rel}: kernel top-level caps must be empty, found caps: [$inner]")
                            }
                        }
                    }
                }
            }
        }

        # Check every Dep { ... } block outside strings/comments
        $inStr = $false
        $escaped = $false
        $len = $cleanText.Length
        for ($i = 0; $i -lt $len; $i++) {
            $ch = $cleanText[$i]
            if ($inStr) {
                if ($escaped) {
                    $escaped = $false
                    continue
                }
                if ($ch -eq '\') {
                    $escaped = $true
                    continue
                }
                if ($ch -eq '"') {
                    $inStr = $false
                }
                continue
            }
            if ($ch -eq '"') {
                $inStr = $true
                continue
            }
            if ($ch -eq 'D' -and ($i + 3) -le $len -and $cleanText.Substring($i, 3) -ceq 'Dep') {
                $beforeOk = ($i -eq 0) -or ($cleanText[$i - 1] -notmatch '[A-Za-z0-9_]')
                if ($beforeOk) {
                    $afterMatch = [regex]::Match($cleanText.Substring($i + 3), '^\s*\{')
                    if ($afterMatch.Success) {
                        $openIdx = $i + 3 + $afterMatch.Length - 1
                        $depBody = Get-BalancedBlock -Text $cleanText -OpenBraceIndex $openIdx
                        if ($null -ne $depBody) {
                            $depDepth1 = Get-DepthOneText -BlockBody $depBody -KeepStrings $true
                            $nameMatches = [regex]::Matches($depDepth1, '\bname\s*:\s*"([^"]*)"')
                            foreach ($nm in $nameMatches) {
                                $depName = $nm.Groups[1].Value
                                if ($depName -cmatch '^(bls|jwt|kzg|merkle|secp256k1|tls)$') {
                                    $violations.Add("${rel}: forbidden unaudited crypto Dep name '$depName'")
                                }
                            }
                        }
                    }
                }
            }
        }
    }
    return $violations
}

function Test-BalancedArgListViolation {
    param(
        [string]$Text,
        [string]$SubWord,
        [ref]$StillOpen
    )
    $stackCh = New-Object System.Collections.Generic.List[char]
    $stackPos = New-Object System.Collections.Generic.List[int]
    $inS = $false
    $inD = $false
    $esc = $false
    $listPat = '(?i)blood.*,.*["'']' + $SubWord + '["'']'
    for ($i = 0; $i -lt $Text.Length; $i++) {
        $c = $Text[$i]
        if ($inS) {
            if ($esc) { $esc = $false }
            elseif ($c -eq '\') { $esc = $true }
            elseif ($c -eq "'") { $inS = $false }
            continue
        }
        if ($inD) {
            if ($esc) { $esc = $false }
            elseif ($c -eq '\') { $esc = $true }
            elseif ($c -eq '"') { $inD = $false }
            continue
        }
        if ($c -eq "'") { $inS = $true; continue }
        if ($c -eq '"') { $inD = $true; continue }
        if ($c -eq '(' -or $c -eq '[') {
            $stackCh.Add($c)
            $stackPos.Add($i)
            continue
        }
        if ($stackCh.Count -gt 0) {
            $top = $stackCh[$stackCh.Count - 1]
            if (($c -eq ')' -and $top -eq '(') -or ($c -eq ']' -and $top -eq '[')) {
                $startIdx = $stackPos[$stackPos.Count - 1]
                $slice = $Text.Substring($startIdx, $i - $startIdx + 1)
                $stackCh.RemoveAt($stackCh.Count - 1)
                $stackPos.RemoveAt($stackPos.Count - 1)
                if ($slice -match $listPat) {
                    $StillOpen.Value = $false
                    return $true
                }
            }
        }
    }
    $StillOpen.Value = ($stackCh.Count -gt 0)
    return $false
}

function Test-ForbiddenGuardLine {
    param(
        [string]$Line,
        [string]$SubWord,
        [ref]$Pending
    )
    if ($Line -match '^\s*(?:#|//)') {
        return $false
    }
    $code = Remove-ScriptLineComment -Line $Line
    if ([string]::IsNullOrWhiteSpace($code)) {
        return $false
    }
    # Retain open balanced argument lists across lines, including intervening comments.
    $buf = if ([string]::IsNullOrEmpty($Pending.Value)) { $code } else { $Pending.Value + ' ' + $code }
    $Pending.Value = ''
    $cmdGuardPattern = '(?i)(?:(?<![A-Za-z0-9_])blood(?:\.exe)?\b|["'']?\$(?:env:)?\{?[A-Za-z0-9_]*blood[A-Za-z0-9_]*\}?|["'']?\$\{\{\s*env\.(?:fp_)?blood_bin\s*\}\})["'']?\s+["'']?' + $SubWord + '\b'
    $stillOpen = $false
    $hitList = Test-BalancedArgListViolation -Text $buf -SubWord $SubWord -StillOpen ([ref]$stillOpen)
    if (($code -match $cmdGuardPattern) -or $hitList) {
        return $true
    }
    if ($stillOpen) {
        $Pending.Value = $buf
    }
    return $false
}

function Get-ForbiddenGuardViolations {
    param(
        [string]$ScanRoot,
        [string]$RepoRoot,
        [bool]$IncludeWorkflows
    )
    $violations = New-Object System.Collections.Generic.List[string]
    $subWord = 'doc' + 'tor'
    $pyExt = '.p' + 'y'
    $allowedExts = @($pyExt, '.sh', '.ps1', '.yml', '.yaml')
    $skipBootstrap = 'toolchain/' + 'bootstrap_' + 'blood' + $pyExt

    $files = Get-ChildItem -LiteralPath $ScanRoot -Recurse -Force -File
    foreach ($file in $files) {
        $ext = $file.Extension.ToLowerInvariant()
        if ($allowedExts -notcontains $ext) {
            continue
        }
        $rel = Get-RelativeUnixPath -BasePath $ScanRoot -FullPath $file.FullName
        if ($rel -cin @($skipBootstrap, 'ci/quarantine.sh', 'ci/quarantine.ps1')) {
            continue
        }
        $pending = ''
        $lines = [System.IO.File]::ReadAllLines($file.FullName, [System.Text.Encoding]::UTF8)
        for ($idx = 0; $idx -lt $lines.Length; $idx++) {
            if (Test-ForbiddenGuardLine -Line $lines[$idx] -SubWord $subWord -Pending ([ref]$pending)) {
                $violations.Add("${rel}:$($idx + 1): forbidden blood $subWord invocation")
            }
        }
    }

    if ($IncludeWorkflows -and -not [string]::IsNullOrEmpty($RepoRoot)) {
        $wfDir = [System.IO.Path]::Combine($RepoRoot, '.github', 'workflows')
        if (Test-Path -LiteralPath $wfDir -PathType Container) {
            $wfFiles = Get-ChildItem -LiteralPath $wfDir -Force -File | Where-Object { $_.Extension -ieq '.yml' -or $_.Extension -ieq '.yaml' }
            foreach ($wf in $wfFiles) {
                $pending = ''
                $lines = [System.IO.File]::ReadAllLines($wf.FullName, [System.Text.Encoding]::UTF8)
                for ($idx = 0; $idx -lt $lines.Length; $idx++) {
                    if (Test-ForbiddenGuardLine -Line $lines[$idx] -SubWord $subWord -Pending ([ref]$pending)) {
                        $violations.Add(".github/workflows/$($wf.Name):$($idx + 1): forbidden blood $subWord invocation")
                    }
                }
            }
        }
    }

    return $violations
}

function Invoke-QuarantineSelfTest {
    $tmpRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("fp-quarantine-selftest-" + [Guid]::NewGuid().ToString('N'))
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $subWord = 'doc' + 'tor'
    try {
        # 1. std.Unsafe in nested fake foo/sys_ffi/bad.blood -> REJECT
        $f1 = [System.IO.Path]::Combine($tmpRoot, 'case1', 'foo', 'sys_ffi')
        New-Item -ItemType Directory -Path $f1 -Force | Out-Null
        [System.IO.File]::WriteAllText((Join-Path $f1 'bad.blood'), "import std.Unsafe`n", $utf8NoBom)
        $v1 = @(Get-SourceViolations -ScanRoot (Join-Path $tmpRoot 'case1'))
        if ($v1.Count -eq 0) {
            throw "Self-test case 1 FAILED: nested foo/sys_ffi std.Unsafe was not rejected"
        }

        # 2. Unseeded std.Map without blood-hazard-allow -> REJECT
        $f2 = Join-Path $tmpRoot 'case2'
        New-Item -ItemType Directory -Path $f2 -Force | Out-Null
        [System.IO.File]::WriteAllText((Join-Path $f2 'map.blood'), "let m = std.Map.new()`n", $utf8NoBom)
        $v2 = @(Get-SourceViolations -ScanRoot $f2)
        if ($v2.Count -eq 0) {
            throw "Self-test case 2 FAILED: unseeded std.Map was not rejected"
        }

        # 3. kernel/package.blood with top-level caps: [.Fs] and nested dep caps: [] -> REJECT
        $f3 = [System.IO.Path]::Combine($tmpRoot, 'case3', 'kernel')
        New-Item -ItemType Directory -Path $f3 -Force | Out-Null
        $badKernelManifest = @"
Package {
    name: "fractalpus_kernel"
    version: "0.1.0"
    caps: [.Fs]
    deps: [
        Dep { name: "x", source: .Path { path: "../x" }, caps: [] }
    ]
}
"@
        [System.IO.File]::WriteAllText((Join-Path $f3 'package.blood'), $badKernelManifest, $utf8NoBom)
        $v3 = @(Get-ManifestViolations -ScanRoot (Join-Path $tmpRoot 'case3'))
        if ($v3.Count -eq 0) {
            throw "Self-test case 3 FAILED: kernel/package.blood with caps: [.Fs] was not rejected"
        }

        # 4. Dep { source: .Path { path: "../x" }, name: "tls" } -> REJECT
        $f4 = [System.IO.Path]::Combine($tmpRoot, 'case4', 'mod')
        New-Item -ItemType Directory -Path $f4 -Force | Out-Null
        $badDepManifest = @"
Package {
    name: "mod"
    version: "0.1.0"
    caps: []
    deps: [
        Dep { source: .Path { path: "../x" }, name: "tls" }
    ]
}
"@
        [System.IO.File]::WriteAllText((Join-Path $f4 'package.blood'), $badDepManifest, $utf8NoBom)
        $v4 = @(Get-ManifestViolations -ScanRoot (Join-Path $tmpRoot 'case4'))
        if ($v4.Count -eq 0) {
            throw "Self-test case 4 FAILED: unaudited crypto Dep name 'tls' was not rejected"
        }

        # 5. Forbidden blood <doc+tor> invocation forms in script fixtures -> REJECT ALL
        $pyExt = '.p' + 'y'
        $forbiddenFixtures = @(
            @{ File = 'c5a.sh'; Body = "blood $subWord --fix`n"; Label = 'plain blood cmd' },
            @{ File = 'c5b.ps1'; Body = "blood.exe $subWord --fix`n"; Label = 'blood.exe cmd' },
            @{ File = 'c5c.sh'; Body = "`"`$BLOOD_BIN`" $subWord`n"; Label = 'quoted $BLOOD_BIN' },
            @{ File = 'c5d.sh'; Body = "`"`${FP_BLOOD_BIN}`" $subWord`n"; Label = 'quoted ${FP_BLOOD_BIN}' },
            @{ File = 'c5e.yml'; Body = "run: `${{ env.BLOOD_BIN }} $subWord`n"; Label = 'GHA env.BLOOD_BIN' },
            @{ File = "c5f$pyExt"; Body = "subprocess.run([`"blood`", `"$subWord`"])`n"; Label = 'list ["blood", cmd]' },
            @{ File = "c5g$pyExt"; Body = "subprocess.run(('blood', '$subWord'))`n"; Label = "tuple ('blood', cmd)" },
            @{ File = "c5h$pyExt"; Body = "subprocess.run([`"blood.exe`", `"$subWord`"])`n"; Label = 'list ["blood.exe", cmd]' },
            @{ File = "c5i$pyExt"; Body = "subprocess.Popen([blood_bin, `"$subWord`"])`n"; Label = 'list [blood_bin, cmd]' },
            @{ File = "c5j$pyExt"; Body = "subprocess.run([`n    `"blood`", # executable`n    `"$subWord`",`n])`n"; Label = 'multiline argument list' },
            @{ File = 'c5k.ps1'; Body = "& `"C:/Program Files/blood.exe`" `"$subWord`"`n"; Label = 'quoted executable path' },
            @{ File = "c5l$pyExt"; Body = "subprocess.run([str(blood_bin), `"$subWord`"])`n"; Label = 'nested call str(blood_bin)' },
            @{ File = "c5m$pyExt"; Body = "subprocess.run([os.environ[`"BLOOD_BIN`"], `"$subWord`"])`n"; Label = 'nested subscript os.environ[BLOOD_BIN]' }
        )
        foreach ($fx in $forbiddenFixtures) {
            $fxDir = Join-Path $tmpRoot ('case5_' + [System.IO.Path]::GetFileNameWithoutExtension($fx.File))
            New-Item -ItemType Directory -Path $fxDir -Force | Out-Null
            [System.IO.File]::WriteAllText((Join-Path $fxDir $fx.File), $fx.Body, $utf8NoBom)
            $vx = @(Get-ForbiddenGuardViolations -ScanRoot $fxDir -RepoRoot '' -IncludeWorkflows $false)
            if ($vx.Count -eq 0) {
                throw "Self-test case 5 FAILED ($($fx.Label)): forbidden invocation was not rejected"
            }
        }

        # 6. Positive control: literals in quotes + valid kernel/package.blood + valid hazard-allow comment -> PASS
        $f6 = [System.IO.Path]::Combine($tmpRoot, 'case6', 'kernel')
        New-Item -ItemType Directory -Path $f6 -Force | Out-Null
        $goodSrc = 'let s = "std.Unsafe std.Map std.crypto"' + "`n" +
            '// std.Unsafe std.Map' + "`n" +
            '// blood-hazard-allow: unseeded-map: audited' + "`n" +
            'let m1 = std.Map.new()' + "`n" +
            'let m2 = std.Map.new() // blood-hazard-allow: unseeded-map: audited' + "`n"
        [System.IO.File]::WriteAllText((Join-Path $f6 'ok.blood'), $goodSrc, $utf8NoBom)
        $goodKernelManifest = @"
Package {
    name: "fractalpus_kernel"
    version: "0.1.0"
    caps: []
    test_caps: [.Clock]
}
"@
        [System.IO.File]::WriteAllText((Join-Path $f6 'package.blood'), $goodKernelManifest, $utf8NoBom)
        $vpSrc = @(Get-SourceViolations -ScanRoot (Join-Path $tmpRoot 'case6'))
        $vpMan = @(Get-ManifestViolations -ScanRoot (Join-Path $tmpRoot 'case6'))
        $vpGrd = @(Get-ForbiddenGuardViolations -ScanRoot (Join-Path $tmpRoot 'case6') -RepoRoot '' -IncludeWorkflows $false)
        if (($vpSrc.Count + $vpMan.Count + $vpGrd.Count) -ne 0) {
            throw "Self-test case 6 FAILED: positive control rejected: $($vpSrc + $vpMan + $vpGrd -join '; ')"
        }

        # 7. String-literal blood-hazard-allow spoof (same line and prev line) -> REJECT
        $f7 = Join-Path $tmpRoot 'case7'
        New-Item -ItemType Directory -Path $f7 -Force | Out-Null
        $spoofSrc = 'let s = "// blood-hazard-allow: unseeded-map: fake"' + "`n" + 'let m = std.Map.new()' + "`n"
        [System.IO.File]::WriteAllText((Join-Path $f7 'spoof.blood'), $spoofSrc, $utf8NoBom)
        $v7 = @(Get-SourceViolations -ScanRoot $f7)
        if ($v7.Count -eq 0) {
            throw "Self-test case 7 FAILED: string-literal blood-hazard-allow spoof was not rejected"
        }

        # 8. Inline string-literal spoof on same line as std.Map -> REJECT
        $f8 = Join-Path $tmpRoot 'case8'
        New-Item -ItemType Directory -Path $f8 -Force | Out-Null
        $spoofInline = 'let s = "// blood-hazard-allow: unseeded-map: fake"; let m = std.Map.new()' + "`n"
        [System.IO.File]::WriteAllText((Join-Path $f8 'spoof_inline.blood'), $spoofInline, $utf8NoBom)
        $v8 = @(Get-SourceViolations -ScanRoot $f8)
        if ($v8.Count -eq 0) {
            throw "Self-test case 8 FAILED: inline string-literal blood-hazard-allow spoof was not rejected"
        }

        # 9. Empty reason in blood-hazard-allow comment -> REJECT
        $f9 = Join-Path $tmpRoot 'case9'
        New-Item -ItemType Directory -Path $f9 -Force | Out-Null
        $emptyReason = '// blood-hazard-allow: unseeded-map:   ' + "`n" + 'let m = std.Map.new()' + "`n"
        [System.IO.File]::WriteAllText((Join-Path $f9 'empty_reason.blood'), $emptyReason, $utf8NoBom)
        $v9 = @(Get-SourceViolations -ScanRoot $f9)
        if ($v9.Count -eq 0) {
            throw "Self-test case 9 FAILED: empty-reason blood-hazard-allow was not rejected"
        }

        # 10. Form-feed-only reason in blood-hazard-allow comment -> REJECT
        $f10 = Join-Path $tmpRoot 'case10'
        New-Item -ItemType Directory -Path $f10 -Force | Out-Null
        $ffReason = "// blood-hazard-allow: unseeded-map: `f`nlet m = std.Map.new()`n"
        [System.IO.File]::WriteAllText((Join-Path $f10 'ff_reason.blood'), $ffReason, $utf8NoBom)
        $v10 = @(Get-SourceViolations -ScanRoot $f10)
        if ($v10.Count -eq 0) {
            throw "Self-test case 10 FAILED: form-feed-only blood-hazard-allow was not rejected"
        }

        Write-Host "Quarantine self-test passed (22/22 fixtures: 13 forbidden command forms, 4 source/manifest negative, 4 annotation negative, 1 positive control)."
    } finally {
        if (Test-Path -LiteralPath $tmpRoot) {
            Remove-Item -LiteralPath $tmpRoot -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

if (-not $SkipSelfTest) {
    Invoke-QuarantineSelfTest
}
if ($SelfTestOnly) {
    exit 0
}

$ciDir = $PSScriptRoot
$nativeDir = Split-Path -Parent $ciDir
$repoRoot = Split-Path -Parent $nativeDir
$scanRoot = [Environment]::GetEnvironmentVariable('FP_BLOOD_SCAN_ROOT')
if ([string]::IsNullOrEmpty($scanRoot)) {
    $scanRoot = $nativeDir
} elseif (-not [System.IO.Path]::IsPathRooted($scanRoot)) {
    $scanRoot = Join-Path (Get-Location).Path $scanRoot
}

$allViolations = New-Object System.Collections.Generic.List[string]
foreach ($v in (Get-SourceViolations -ScanRoot $scanRoot)) { $allViolations.Add($v) }
foreach ($v in (Get-ManifestViolations -ScanRoot $scanRoot)) { $allViolations.Add($v) }
foreach ($v in (Get-ForbiddenGuardViolations -ScanRoot $scanRoot -RepoRoot $repoRoot -IncludeWorkflows $true)) { $allViolations.Add($v) }

if ($allViolations.Count -gt 0) {
    Write-Host "Quarantine violations detected ($($allViolations.Count)):"
    foreach ($v in $allViolations) {
        Write-Host "  ERROR: $v"
    }
    exit 1
}

Write-Host "Quarantine scan passed cleanly on: $scanRoot"
