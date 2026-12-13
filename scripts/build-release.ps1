# build-release.ps1 — portable release pipeline
#
# Produces a portable ZIP that ships javdbmagnet.exe + sidecar.exe in a
# single folder. End-users extract the zip and double-click the exe —
# no installer, no Program Files, no Start Menu entry, no registry.
#
# Pipeline:
#   1. Build sidecar.exe         (npm run sidecar:build → app/src-tauri/binaries/...)
#   2. Build frontend + Rust exe (npx tauri build --no-bundle from app/)
#                                 — single CLI call enables the
#                                 `tauri/custom-protocol` feature so the
#                                 release binary embeds dist/ instead of
#                                 reaching for the dev server
#   3. Stage release/JavDBMagnet/ (javdbmagnet.exe + sidecar.exe + README.txt
#                                 + LICENSE.txt + THIRD_PARTY_NOTICES.txt)
#   4. Audit staging dir         (whitelist: the five files above; nothing else)
#   5. Binary content scan       (tokens / magnets / Cloudflare cookies must NOT
#                                 appear in either exe)
#   6. Source secret scan        (same patterns, case-insensitive, over every
#                                 tracked text file; no file-level exemptions —
#                                 known fixtures are allowlisted by exact
#                                 value. Fails closed on unreadable files, on
#                                 an eligible/scanned mismatch, and on 0 files)
#   7. Compress-Archive → release/JavDBMagnet_<version>_portable.zip
#   8. SHA256 for zip + 2 exes  → release/SHA256SUMS.txt
#   9. Write release/release-manifest.json
#  10. Print final paths
#
# Any audit / scan failure → exit 1. Half-baked staging stays for inspection.
#
# Code signing is NOT performed. $env:SIGN -eq "1" emits a placeholder
# warning; wire signtool / osslsigncode here once a cert exists.
#
# Run:
#     pwsh -File scripts\build-release.ps1
# Or from app/:
#     npm run release

param(
    # Run ONLY the source secret scan and exit. No build, no staging, no zip.
    # Added so this gate can actually be executed and red-tested on its own:
    # a full release run costs minutes of PyInstaller + cargo before it would
    # ever reach the scan.
    [switch]$AuditOnly,

    # Run ONLY the binary scan against one file and exit. The binary scan was
    # the one path with no test coverage — -AuditOnly never reaches it — and
    # that is exactly where the last release-blocking regression hid.
    [string]$AuditBinary = "",

    # Maintenance aid: write every match that is NOT in the allowlist to this
    # path, one per line, so the allowlist can be regenerated exactly rather
    # than reconstructed by guesswork. Deliberately a file and not console
    # output — the console is where a real leak would get copied into a CI log.
    [string]$DumpUnmatched = ""
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

# Truncate first: Add-Content appends, so a second run silently mixes this
# run's values with the previous run's. The dump exists to be reviewed by hand
# before entries reach the allowlist; a stale line in it is a bad decision.
#
# This block sits AFTER $ErrorActionPreference on purpose. It used to run
# before it, so a Remove-Item that failed but left the path appendable — a
# locked or ACL-restricted file on Windows — was a non-terminating error that
# nothing noticed, and the run then appended to stale content. Failing to
# truncate must abort, not degrade silently: the whole value of this file is
# that a human trusts every line in it is from this run.
if ($DumpUnmatched) {
    if (Test-Path -LiteralPath $DumpUnmatched -PathType Container) {
        # Remove-Item on a non-empty directory PROMPTS for confirmation. In a
        # non-interactive run that either hangs or dies with an unhelpful null
        # reference, which is a worse failure than the stale-append it was
        # added to prevent. Reject the input instead of trying to delete it.
        Write-Host ("[FAIL] -DumpUnmatched must be a file path, not a directory: " + $DumpUnmatched) -ForegroundColor Red
        exit 1
    }
    if (Test-Path -LiteralPath $DumpUnmatched) {
        Remove-Item -LiteralPath $DumpUnmatched -Force -Confirm:$false -ErrorAction Stop
    }
}

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
$ScriptDir     = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot      = Split-Path -Parent $ScriptDir
$AppDir        = Join-Path $RepoRoot "app"
$TauriSrcDir   = Join-Path $AppDir "src-tauri"
$CargoOutDir   = Join-Path $TauriSrcDir "target\release"
$BinariesDir   = Join-Path $TauriSrcDir "binaries"
$ReleaseOutDir = Join-Path $RepoRoot "release"

# Sidecar artifact path produced by build_sidecar.py
$SidecarSource = Join-Path $BinariesDir "sidecar-x86_64-pc-windows-msvc.exe"

# Read version straight from app/package.json so the zip name follows it.
$PkgJsonPath = Join-Path $AppDir "package.json"
$pkgJson = Get-Content $PkgJsonPath -Raw -Encoding utf8 | ConvertFrom-Json
$Version = $pkgJson.version
$PortableFolderName = "JavDBMagnet"
$StagingDir = Join-Path $ReleaseOutDir $PortableFolderName
$ZipName    = "JavDBMagnet_${Version}_portable.zip"
$ZipPath    = Join-Path $ReleaseOutDir $ZipName

function Step($title) {
    Write-Output ""
    Write-Output "==> $title"
}
function Ok($msg)   { Write-Output "    [OK]   $msg" }
function Warn($msg) { Write-Output "    [WARN] $msg" }
function FailExit($msg) {
    Write-Output ""
    Write-Output "[FAIL] $msg"
    exit 1
}
# ---------------------------------------------------------------------------
# Step 0: Prepare release/ output dir
# ---------------------------------------------------------------------------

$Patterns = @(
    # Every pattern below is matched case-INSENSITIVELY (see $RxOpts). URI
    # schemes are case-insensitive per RFC 3986, and this project's own parser
    # agrees: sidecar.py lower-cases before its `startswith("magnet:")` check
    # and _REDACT_MAGNET_RX carries re.IGNORECASE. A case-sensitive scan would
    # therefore miss `MAGNET:?XT=URN:BTIH:...` — a string production happily
    # accepts and interns. Verified: register_magnets returns ok for the
    # upper-case form while the old pattern did not match it at all.
    # GREEDY `{40,}`, not `{40}` and not `{40}(?!hex)`. All three were tried:
    #   {40}            — a 42-hex value matches its first 40 chars, and if
    #                     those 40 are allowlisted the real value passes.
    #   {40}(?![hex])   — a 42-hex value then matches NOTHING AT ALL (the
    #                     lookahead fails at every start offset), which is a
    #                     bigger hole than the one it was meant to close. This
    #                     was caught by executing the red test, not by reading.
    #   {40,}           — consumes the whole run, so anything longer than an
    #                     allowlisted literal is a distinct value and fails.
    @{ name = 'urn:btih:<40+hex>';           rx = 'urn:btih:[a-fA-F0-9]{40,}' },
    # BitTorrent v1 infohashes are 40 hex OR 32 base32 (BEP 9); v2 uses a
    # different URN entirely (`urn:btmh:`, BEP 52). An earlier commit message
    # claimed "64-hex btih v2" — that form does not exist. Cover all three.
    @{ name = 'urn:btih:<32+base32>';        rx = 'urn:btih:[A-Z2-7]{32,}' },
    @{ name = 'urn:btmh: (BitTorrent v2)';   rx = 'urn:bt' + 'mh:[a-fA-F0-9]{10,}' },
    # `{16,}` rather than `+`: redact_magnet()'s output is a fixed 8 hex chars,
    # so `+` made this pattern flag the project's own CORRECTLY REDACTED form.
    # Real v1 infohashes are 40 hex (or 32 base32); 16 is a safe floor that
    # passes the 8-char redacted form and catches every real length.
    # Floor of 1, matching production: register_magnets accepts
    # `magnet:?xt=urn:btih:abc`.
    #
    # No atomic group and no ellipsis lookahead here any more. That construct
    # was meant to exempt redact_magnet()'s own `<8hex>...` output, but it
    # exempted EVERY short hash followed by an ellipsis — so
    # `magnet:?xt=urn:btih:abc` + `...` + a real trailing secret, which
    # production stores,
    # produced zero hits. The redacted form is a fixed set of literals, so it
    # belongs in the allowlist like every other known-safe string; expressing it
    # as a pattern exemption made the hole wider than the thing it excused.
    #
    # `.` is INSIDE the value class on purpose. Without it the match for
    # `...abc...RealSecret` would stop at the first dot and yield the same value
    # as the harmless `...abc...`, so allowlisting the redacted form would
    # re-open the identical hole through the allowlist instead of the regex.
    # With `.` included the two produce different values and only the exact
    # redacted literal is exempt.
    @{ name = 'magnet:?xt=';                 rx = 'magnet:\?xt=urn:bt' + '[im]h:[a-zA-Z0-9.]{1,}' },
    @{ name = 'Cloudflare clearance cookie'; rx = 'cf' + '_clearance[\u0009\u000B-\u000C\u001C-\u0020\u0085\u00A0\u1680\u2000-\u200A\u2028-\u2029\u202F\u205F\u3000]*=[\u0009\u000B-\u000C\u001C-\u0020\u0085\u00A0\u1680\u2000-\u200A\u2028-\u2029\u202F\u205F\u3000]*["'']?' + '[^;\r\n]{1,}' },
    @{ name = 'Cloudflare bot cookie';       rx = '__cf' + '_bm[\u0009\u000B-\u000C\u001C-\u0020\u0085\u00A0\u1680\u2000-\u200A\u2028-\u2029\u202F\u205F\u3000]*=[\u0009\u000B-\u000C\u001C-\u0020\u0085\u00A0\u1680\u2000-\u200A\u2028-\u2029\u202F\u205F\u3000]*["'']?' + '[^;\r\n]{1,}' },
    @{ name = 'JavDB session cookie';        rx = '_jdb' + '_session[\u0009\u000B-\u000C\u001C-\u0020\u0085\u00A0\u1680\u2000-\u200A\u2028-\u2029\u202F\u205F\u3000]*=[\u0009\u000B-\u000C\u001C-\u0020\u0085\u00A0\u1680\u2000-\u200A\u2028-\u2029\u202F\u205F\u3000]*["'']?' + '[^;\r\n]{1,}' },
    @{ name = 'remember_me_token=';          rx = 'remember_me_token[\u0009\u000B-\u000C\u001C-\u0020\u0085\u00A0\u1680\u2000-\u200A\u2028-\u2029\u202F\u205F\u3000]*=[\u0009\u000B-\u000C\u001C-\u0020\u0085\u00A0\u1680\u2000-\u200A\u2028-\u2029\u202F\u205F\u3000]*["'']?' + '[^;\r\n]{1,}' },
    # token68 (RFC 7235) allows -._~+/ and trailing '='; the old [A-Za-z0-9_-]
    # stopped at the first '.' and reported a truncated match.
    @{ name = 'Authorization bearer header'; rx = 'Authorization:[\u0009\u000B-\u000C\u001C-\u0020\u0085\u00A0\u1680\u2000-\u200A\u2028-\u2029\u202F\u205F\u3000]*' + 'Bearer[\u0009\u000B-\u000C\u001C-\u0020\u0085\u00A0\u1680\u2000-\u200A\u2028-\u2029\u202F\u205F\u3000]+' + '[A-Za-z0-9_.~+/=-]{1,}' },
    @{ name = 'Bearer <token>';              rx = 'Bearer[\u0009\u000B-\u000C\u001C-\u0020\u0085\u00A0\u1680\u2000-\u200A\u2028-\u2029\u202F\u205F\u3000]+' + '[A-Za-z0-9_.~+/=-]{1,}' },
    @{ name = 'RD_API_TOKEN=<value>';        rx = 'RD_API' + '_TOKEN[\u0009\u000B-\u000C\u001C-\u0020\u0085\u00A0\u1680\u2000-\u200A\u2028-\u2029\u202F\u205F\u3000]*=[\u0009\u000B-\u000C\u001C-\u0020\u0085\u00A0\u1680\u2000-\u200A\u2028-\u2029\u202F\u205F\u3000]*["'']?' + '[^;\r\n]{1,}' }
)

# All regex evaluation in this script goes through these options. See the
# comment above $Patterns for why IgnoreCase is not optional here.
# NOTE: script scope, defined BEFORE the binary scan. It lived inside
# Invoke-SourceSecretScan until the binary scan started using it too — and
# the binary scan runs FIRST, so under Set-StrictMode the release aborted
# on an undefined variable. Third instance of the same mistake: moving code
# into a function silently rebinds every name it assigns.
# Known-synthetic literals, allowlisted BY EXACT VALUE rather than by file.
#
# The previous design skipped whole files (commands.rs, legacy_import.rs,
# tests/, *.test.ts, four prose docs, and this script). That exempted ~23 text
# files INCLUDING production Rust and the gate itself: any real token later
# pasted into them would never have been seen. "Every tracked file" was not
# true.
#
# Now nothing is exempt. Every tracked text file is scanned, and a match only
# passes if its exact text appears below. Each entry is a fixture whose
# synthetic nature is self-evident (DEADBEEF / repeated nibbles / sequential
# counters / obvious placeholder session names), except the one PoC hash in the
# security-audit archive, which demonstrates a dedupe-key collision where the
# point is that the SAME arbitrary string appears twice.
#
# Adding an entry here is a visible, reviewable diff line — unlike adding a
# file to a skip list, which blinds the scanner to everything in that file
# forever. A NEW fixture will fail the build until it is listed; that is the
# intended cost.
$AllowFile = Join-Path $ScriptDir "release-scan-allowlist.txt"
if (-not (Test-Path -LiteralPath $AllowFile)) { FailExit ("Missing allowlist: " + $AllowFile) }
# `# [source]` / `# [binary]` headers split the file. Anything before the first
# header belongs to source.
$AllowRaw = @()
$section = 'source'
# value -> line number in the data file, so a stale entry can be reported by
# position instead of by content.
# Same comparer for the same reason: two entries differing only by case are two
# different entries here, and reporting one under the other's line number would
# point a maintainer at the wrong line.
$AllowLineNumbers = New-Object 'System.Collections.Generic.Dictionary[string,int]' ([System.StringComparer]::Ordinal)
$AllowLineNo = 0
foreach ($line in (Get-Content -LiteralPath $AllowFile -Encoding utf8)) {
    $AllowLineNo++
    $secHdr = [regex]::Match($line, '^#\s*\[(source|binary)\]\s*$')
    if ($secHdr.Success) { $section = $secHdr.Groups[1].Value; continue }
    if (-not $line -or $line.StartsWith('#')) { continue }
    $AllowRaw += [pscustomobject]@{ section = $section; value = $line }
    if (-not $AllowLineNumbers.ContainsKey($line)) { $AllowLineNumbers[$line] = $AllowLineNo }
}
$AllowedLiterals = @($AllowRaw | Where-Object { $_.section -eq 'source' } | ForEach-Object { $_.value })

$BinaryAllowedLiterals = @(
    $AllowRaw | Where-Object { $_.section -eq 'binary' } | ForEach-Object { $_.value }
)

$BinaryPatterns = @(
    $Patterns | ForEach-Object {
        @{ name = $_.name; rx = $_.rx.Replace('[^;\r\n]', '[^;\r\n\x00]') }
    }
)

$RxOpts = [System.Text.RegularExpressions.RegexOptions]::IgnoreCase

$ScanFail = $false
$BinaryHitCount = 0
# Which source allowlist literals actually matched something this run. An entry
# that matches nothing is a permanent exemption for a value the repo no longer
# contains — dead weight at best, and at worst a pre-approved hole for the day
# that exact string comes back as a real secret. -DumpUnmatched finds what to
# ADD; nothing found what to REMOVE, and a stale `Bearer ` entry survived in
# the list until a test happened to trip over it.
# Ordinal, case-SENSITIVE. A plain `@{}` is case-insensitive while matching uses
# `-ccontains`, so `<name>=abc` being present marked `<name>=ABC` as used and the
# stale variant stayed silently pre-approved. This list already carries several
# case variants of the same value on purpose (`magnet:` vs `MAGNET:`), so the
# two comparers must agree.
$AllowedUsed = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::Ordinal)
# We decode the binary bytes both as ASCII *and* UTF-16LE because PE
# images routinely embed strings in both encodings:
#   - ASCII / UTF-8 covers Rust &str literals, format!() output, and
#     anything wired through libc-style APIs.
#   - UTF-16LE covers strings handed to the Win32 wide API (e.g. a
#     `let path = format!("HKCU\\...\\{}", token);` later passed to
#     `RegOpenKeyExW`), which would otherwise sail past an ASCII-only
#     scan even though the secret material is plainly readable in a
#     hex dump.
# Running both passes is cheap (two regex sweeps over the same byte
# blob); failing to do it would silently halve the scan's coverage.
$Encodings = @(
    @{ label = 'ASCII';      encoding = [System.Text.Encoding]::ASCII },
    @{ label = 'UTF-16LE';   encoding = [System.Text.Encoding]::Unicode },
    # UTF-16BE too. Reading raw bytes fixed the BOM-less UTF-16LE hole but lost
    # what Get-Content did give us for free: BOM detection. A UTF-16BE file
    # decoded as ASCII or UTF-16LE yields interleaved or byte-swapped text, so a
    # contiguous ASCII credential never reaches the regexes.
    @{ label = 'UTF-16BE';   encoding = [System.Text.Encoding]::BigEndianUnicode },
    # UTF-32 both ways. Same failure as UTF-16BE: the NULs stay between
    # characters under every other decoder, so an ASCII credential is never
    # contiguous and matches nothing.
    @{ label = 'UTF-32LE';   encoding = [System.Text.Encoding]::UTF32 },
    @{ label = 'UTF-32BE';   encoding = (New-Object System.Text.UTF32Encoding $true, $true) }
)


function Get-SourceText {
    <#
      Decode one tracked text file ONCE, correctly.

      Scanning every candidate encoding (what this used to do) is right for a
      binary, which carries no encoding metadata — but for text it is actively
      harmful: a file containing non-ASCII decodes differently under each
      decoder, so the same fixture yields several different "complete values"
      and the exact-value allowlist can never cover them all. commands.rs
      (Chinese help text) hit exactly that and could not be allowlisted.

      BOM wins when present. Otherwise interleaved NULs are the tell for a
      BOM-less UTF-16/32 file — the case that made reading bytes necessary in
      the first place — and everything else is UTF-8.
    #>
    param([byte[]]$Bytes)
    if ($Bytes.Length -ge 4 -and $Bytes[0] -eq 0xFF -and $Bytes[1] -eq 0xFE -and $Bytes[2] -eq 0 -and $Bytes[3] -eq 0) {
        return [System.Text.Encoding]::UTF32.GetString($Bytes, 4, $Bytes.Length - 4)
    }
    if ($Bytes.Length -ge 4 -and $Bytes[0] -eq 0 -and $Bytes[1] -eq 0 -and $Bytes[2] -eq 0xFE -and $Bytes[3] -eq 0xFF) {
        return (New-Object System.Text.UTF32Encoding $true, $true).GetString($Bytes, 4, $Bytes.Length - 4)
    }
    if ($Bytes.Length -ge 2 -and $Bytes[0] -eq 0xFF -and $Bytes[1] -eq 0xFE) {
        return [System.Text.Encoding]::Unicode.GetString($Bytes, 2, $Bytes.Length - 2)
    }
    if ($Bytes.Length -ge 2 -and $Bytes[0] -eq 0xFE -and $Bytes[1] -eq 0xFF) {
        return [System.Text.Encoding]::BigEndianUnicode.GetString($Bytes, 2, $Bytes.Length - 2)
    }
    if ($Bytes.Length -ge 3 -and $Bytes[0] -eq 0xEF -and $Bytes[1] -eq 0xBB -and $Bytes[2] -eq 0xBF) {
        return [System.Text.Encoding]::UTF8.GetString($Bytes, 3, $Bytes.Length - 3)
    }
    # No BOM. Real UTF-8 source never contains NUL, so any NUL means a
    # wide encoding — and the POSITION of the NULs says which one. For ASCII
    # text laid out in 4-byte units, UTF-32LE is `X 00 00 00` (NULs at offsets
    # 1,2,3 mod 4) and UTF-32BE is `00 00 00 X` (NULs at 0,1,2 mod 4); UTF-16
    # alternates every other byte. The previous heuristic only compared even
    # vs odd offsets, which cannot separate UTF-32 from UTF-16 at all — a
    # BOM-less UTF-32 file scanned as garbage and its contents were never seen.
    # Scan the WHOLE file, not a prefix sample. A 1024-byte probe reflects
    # only whatever happens to sit at the head: a BOM-less UTF-16LE file whose
    # first 600 characters are CJK has no NUL in the probe at all, gets called
    # UTF-8, and everything after it is never decoded. The files here are source
    # text — counting bytes over all of them is not a cost worth optimising.
    $probe = $Bytes.Length
    if ($probe -lt 4) { return [System.Text.Encoding]::UTF8.GetString($Bytes) }
    $mod = @(0, 0, 0, 0)
    $nulTotal = 0
    for ($i = 0; $i -lt $probe; $i++) {
        if ($Bytes[$i] -eq 0) { $mod[$i % 4]++; $nulTotal++ }
    }
    if ($nulTotal -eq 0) { return [System.Text.Encoding]::UTF8.GetString($Bytes) }
    $quarter = [int]($probe / 4)
    $nearAll = [int]($quarter * 0.8)
    # Test the HIGH bytes, which are NUL for every BMP character regardless
    # of script. Testing all three low-order residues fails on CJK: U+4E2D in
    # UTF-32LE is `2D 4E 00 00`, so residue 1 carries data and the
    # "three of four are NUL" rule never fires — exactly how a BOM-less UTF-32
    # file kept slipping through.
    #   UTF-32LE  b0 b1 00 00  -> residues 2,3 NUL, residue 0 not
    #   UTF-32BE  00 00 b2 b3  -> residues 0,1 NUL, residue 3 not
    # UTF-16 satisfies neither: its NULs land on alternating residues only.
    if ($mod[2] -ge $nearAll -and $mod[3] -ge $nearAll -and $mod[0] -lt $nearAll) {
        return [System.Text.Encoding]::UTF32.GetString($Bytes)
    }
    if ($mod[0] -ge $nearAll -and $mod[1] -ge $nearAll -and $mod[3] -lt $nearAll) {
        return (New-Object System.Text.UTF32Encoding $true, $true).GetString($Bytes)
    }
    # Otherwise UTF-16; odd-offset NULs mean little-endian ASCII.
    if (($mod[1] + $mod[3]) -ge ($mod[0] + $mod[2])) {
        return [System.Text.Encoding]::Unicode.GetString($Bytes)
    }
    return [System.Text.Encoding]::BigEndianUnicode.GetString($Bytes)
}

function Invoke-SourceSecretScan {

    # ---------------------------------------------------------------------------
    # Step 7: Source secret scan — over EVERY tracked file
    #
    # This used to derive its file list from `git diff <origin/HEAD>..HEAD` plus
    # the working-tree diff. That made coverage depend on where HEAD happened to
    # sit: cutting a release from an already-pushed master left both diffs empty,
    # so the scan walked ZERO files and still wrote `source_secret_hits: 0` into
    # the manifest — a vacuous pass that read exactly like a real one. It was
    # found the hard way: a magnet literal sat in verify-windows-build.ps1 from
    # the commit that introduced it and was never once scanned, until an
    # unrelated edit to that file finally pulled it into the diff.
    #
    # The file list now comes from `git ls-files`, so coverage is a property of
    # the repo rather than of the branch topology. Content is read from disk, so
    # uncommitted edits to tracked files are scanned as they actually are.
    # Untracked files are deliberately out of scope: they are neither committed
    # nor shipped inside the portable zip.
    # ---------------------------------------------------------------------------
    Step "Source secret scan (all tracked text files)"
    # -z + NUL split: without it git quotes paths containing non-ASCII or control
    # characters ("\303\251.md"), and the quoted name matches nothing on disk — the
    # file is then silently dropped from the scan.
    # Windows PowerShell 5.1 decodes native-command output using the console code
    # page, not UTF-8. A tracked filename with non-ASCII characters would come back
    # mangled, Test-Path would then fail to resolve it, and the entry would vanish
    # from the scan. Force UTF-8 for the duration of the git call.
    $prevOutEnc = [Console]::OutputEncoding
    try {
        [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
        $lsRaw = & git -C $RepoRoot ls-files -z
        $lsExit = $LASTEXITCODE
    } finally {
        [Console]::OutputEncoding = $prevOutEnc
    }
    if ($lsExit -ne 0) {
        Write-Error "FATAL: source-secret-scan git ls-files failed (exit $lsExit). Refusing to ship a release without a source scan."
        exit 1
    }
    $sourceFiles = @(($lsRaw -join "") -split "`0" | Where-Object { $_ } | Sort-Object -Unique)
    $skipExt = @('.exe', '.msi', '.zip', '.7z', '.png', '.ico', '.icns', '.dll')


    # $script: scope, not function-local. The manifest at the end of the run
    # reads these, and a plain `$SourceHits = @()` inside a function creates a
    # local that evaporates on return — under Set-StrictMode the manifest step
    # then aborts AFTER the whole build and hashing has already run. Same class
    # of mistake as dropping the $ManifestPath assignment: extracting code into
    # a function silently changed a binding.
    $script:SourceHits     = @()
    $script:SourceEligible = 0   # tracked, non-binary, i.e. in scope
    $script:SourceScanned  = 0   # actually read and regexed
    $script:SourceAllowed  = 0   # matched but present in $AllowedLiterals
    foreach ($rel in $sourceFiles) {
        $full = Join-Path $RepoRoot $rel
        if ($skipExt -contains ([System.IO.Path]::GetExtension($rel).ToLowerInvariant())) { continue }
        # The allowlist data file is the one and only exclusion. See its header.
        if ($rel -eq 'scripts/release-scan-allowlist.txt') { continue }
        $script:SourceEligible++
        # -LiteralPath: a tracked file called `notes[1].md` is a valid wildcard to
        # Test-Path, which would report it missing.
        #
        # Fail CLOSED here, and count the entry as eligible BEFORE testing it. The
        # earlier version skipped unresolvable paths before incrementing, so the
        # eligible-equals-scanned invariant could never detect them — the exact
        # blind spot that invariant was added to close. The working tree is
        # verified clean at Step 0, so every index entry must exist on disk; one
        # that does not means the path came back mangled (encoding) or something
        # changed underneath the build.
        if (-not (Test-Path -LiteralPath $full -PathType Leaf)) {
            FailExit ("Source secret scan could not resolve tracked path: " + $rel + " — refusing to ship a partial scan.")
        }
        # Fail CLOSED on read errors. The old code used -ErrorAction SilentlyContinue
        # and `continue`d on $null, so an unreadable file vanished from the scan
        # while the run still reported success — a file the scanner could not read
        # is exactly the file worth worrying about.
        # Read BYTES, not text. Get-Content -Raw picks an encoding for you, and the
        # default differs between Windows PowerShell 5.1 and PowerShell 7: a
        # BOM-less UTF-16LE file decodes into ASCII interleaved with NULs, so a
        # perfectly readable secret matches nothing while I/O "succeeds" and
        # eligible still equals scanned.
        try {
            $bytes = [System.IO.File]::ReadAllBytes($full)
        } catch {
            FailExit ("Source secret scan could not read " + $rel + ": " + $_.Exception.Message)
        }
        $script:SourceScanned++
        # Same two-encoding sweep the binary scan does, plus a percent-decoded pass
        # of each: production normalises `magnet:?xt=urn%3Abtih%3A<hash>` back to
        # `btih:<hash>` (verified via _magnet_dedupe_key) and interns it, so a scan
        # that only sees the raw bytes misses an escaped magnet entirely.
        # One correct decode, plus a percent-decoded pass: production
        # normalises `magnet:?xt=urn%3Abtih%3A<hash>` back to `btih:<hash>`
        # before interning it, so an escaped magnet must not slip past.
        $decoded = Get-SourceText -Bytes $bytes
        $variants = New-Object System.Collections.Generic.List[string]
        $variants.Add($decoded)
        try {
            $unescaped = [System.Uri]::UnescapeDataString($decoded)
            if ($unescaped -cne $decoded) { $variants.Add($unescaped) }
        } catch { }
        foreach ($text in $variants) {
            foreach ($p in $Patterns) {
                foreach ($m in [regex]::Matches($text, $p.rx, $RxOpts)) {
                    if ($AllowedLiterals -ccontains $m.Value) {
                        $script:SourceAllowed++
                        [void]$script:AllowedUsed.Add($m.Value)
                        continue
                    }
                    if ($DumpUnmatched) { Add-Content -LiteralPath $DumpUnmatched -Value $m.Value -Encoding utf8 }
                    $script:SourceHits += ("      " + $rel + "  [" + $p.name + "]")
                }
            }
        }
    }
    $script:DeadAllowlist = @($AllowedLiterals | Where-Object { -not $script:AllowedUsed.Contains($_) })
    if ($script:DeadAllowlist.Count -gt 0) {
        Write-Host ("    [WARN] " + $script:DeadAllowlist.Count +
            " allowlist entries matched nothing this run (stale exemptions):") -ForegroundColor Yellow
        # Line number + short digest, never the value. The first version echoed
        # the literal, reasoning that a value matching nothing cannot be in the
        # repo — but "not in the repo any more" is exactly the shape of a real
        # credential that was allowlisted by mistake and later removed. Printing
        # it here would copy it into the build/CI log, which is the same
        # persistent artifact -DumpUnmatched exists to avoid writing to.
        $sha = [System.Security.Cryptography.SHA256]::Create()
        try {
            foreach ($dead in $script:DeadAllowlist) {
                $lineNo = $script:AllowLineNumbers[$dead]
                $digest = [BitConverter]::ToString(
                    $sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($dead))).Replace('-', '').Substring(0, 12)
                Write-Host ("      line " + $lineNo + "  sha256:" + $digest) -ForegroundColor Yellow
            }
        } finally { $sha.Dispose() }
        Write-Host "      Remove those lines from scripts/release-scan-allowlist.txt." -ForegroundColor Yellow
    }
    if ($script:SourceHits.Count -gt 0) {
        Write-Host "    Source secret scan LEAK:" -ForegroundColor Red
        # File + pattern only, never the matched text (same reasoning as the binary
        # scan above).
        $script:SourceHits | Sort-Object -Unique | ForEach-Object { Write-Host $_ -ForegroundColor Red }
        Write-Host "    If a hit is a synthetic fixture, add its exact value to `$AllowedLiterals." -ForegroundColor Red
        FailExit "Source secret scan failed"
    }
    # A scan that walked nothing must never report success — that is the exact
    # failure mode this step was rewritten to eliminate, so assert it explicitly
    # instead of trusting the file list to be non-empty.
    if ($script:SourceScanned -eq 0) {
        FailExit "Source secret scan walked 0 files — the scan is not covering anything. Check git ls-files and skipExt."
    }
    if ($script:SourceScanned -ne $script:SourceEligible) {
        FailExit ("Source secret scan read " + $script:SourceScanned + " of " + $script:SourceEligible + " eligible files; refusing to ship a partial scan.")
    }
    Ok ("No unexpected source secrets (" + $script:SourceScanned + " text files scanned, " + $script:SourceAllowed + " allowlisted fixture matches)")
}

function Invoke-BinarySecretScan {
    param([string[]]$Targets)
    $script:ScanFail = $false
    $script:BinaryHitCount = 0
    Step "Binary content scan for embedded secrets"
    foreach ($exe in $Targets) {
        $name = Split-Path $exe -Leaf
        $bytes = [System.IO.File]::ReadAllBytes($exe)
        $hits = @()
        foreach ($enc in $Encodings) {
            $decoded = $enc.encoding.GetString($bytes)
            # Percent-decoded pass for the same reason as the source scan: an
            # escaped magnet is still a magnet by the time production sees it.
            $texts = @($decoded)
            try {
                $u = [System.Uri]::UnescapeDataString($decoded)
                if ($u -cne $decoded) { $texts += $u }
            } catch { }
            foreach ($text in $texts) {
            foreach ($p in $BinaryPatterns) {
                # Allowlist applies here too, and it has to: the app EMBEDS its own
                # cookies.txt template (commands.rs COOKIES_TEMPLATE) containing
                # the cookies.txt example line (session + clearance placeholders). Once
                # the patterns were widened to production's grammar, the binary scan
                # started flagging javdbmagnet.exe against its own help text — every
                # release would have failed. Matching is per-VALUE, not per-file or
                # per-line, so a real secret elsewhere in the same binary is a
                # different match and still fails.
                $regexMatches = @([regex]::Matches($text, $p.rx, $RxOpts) |
                    # A binary-SPECIFIC allowlist. Inheriting the whole source
                    # list exempted every test fixture — including full 40-hex
                    # magnets — inside the shipped exe, where none of them has
                    # any business appearing. The only thing an artifact
                    # legitimately embeds is the cookies.txt help text.
                    Where-Object { $BinaryAllowedLiterals -cnotcontains $_.Value })
                if ($regexMatches.Count -gt 0) {
                    # Artifact + pattern + count ONLY. Never echo the matched value:
                    # the whole point of this step is that a secret reached a binary,
                    # and printing it would copy that secret into the build log —
                    # which, once this runs in CI, is a persistent artifact of its
                    # own. Reproduce locally if you need to see the value.
                    $hits += "      [$($enc.label)] $($p.name)  count=$($regexMatches.Count)"
                    $script:BinaryHitCount += $regexMatches.Count
                }
            }
            }
        }
        if ($hits.Count -gt 0) {
            Write-Host "    [$name] LEAK:" -ForegroundColor Red
            $hits | ForEach-Object { Write-Host $_ -ForegroundColor Red }
            $script:ScanFail = $true
        } else {
            Ok ("[$name] no leak patterns (ASCII + UTF-16LE)")
        }
    }
    if ($ScanFail) { FailExit "Binary content scan failed" }
}

# --------------------------------------------------------------------------
# -AuditOnly: run just the scan and exit. The clean-tree gate is skipped on
# this path ON PURPOSE — red-testing the scanner means planting a secret,
# which necessarily dirties the tree. Never use this mode to ship.
# --------------------------------------------------------------------------
if ($AuditBinary) {
    Write-Output "== AUDIT ONLY: binary scan of $AuditBinary =="
    if (-not (Test-Path -LiteralPath $AuditBinary)) { FailExit ("No such file: " + $AuditBinary) }
    Invoke-BinarySecretScan -Targets @($AuditBinary)
    Write-Output "[PASS] binary scan clean"
    exit 0
}
if ($AuditOnly) {
    Write-Output "== AUDIT ONLY: source secret scan, no build =="
    Invoke-SourceSecretScan
    Write-Output "[PASS] audit-only scan clean"
    exit 0
}

# --------------------------------------------------------------------------
# Step 0: the scanner's own red tests, on the full-build path only.
#
# `npm run release` was made to chain `release:test`, but that only covers the
# npm entry point — and docs/platform/windows-build.md tells people to run
# `pwsh -File scripts\build-release.ps1` directly, which bypassed it entirely.
# A gate that a documented entry point walks around is not a gate. It lives
# here now, so every path that actually produces an artifact runs it.
#
# Audit modes are excluded because the suite itself invokes this script with
# -AuditOnly / -AuditBinary; running the tests there would recurse forever.
# --------------------------------------------------------------------------
$RedTestScript = Join-Path $ScriptDir "test-release-scan.ps1"
if (-not (Test-Path -LiteralPath $RedTestScript)) {
    FailExit ("Missing red-test suite: " + $RedTestScript)
}
Write-Output "==> Step 0: scanner red tests"
# Same host that is running this script, so the tests exercise the engine that
# will actually do the scanning a few lines from now.
$SelfHost = (Get-Process -Id $PID).Path
if (-not $SelfHost) { $SelfHost = 'pwsh' }
& $SelfHost -NoProfile -File $RedTestScript
if ($LASTEXITCODE -ne 0) {
    FailExit "Scanner red tests failed; refusing to build. Fix them before shipping."
}
Write-Output "    [OK]   scanner red tests passed"

function Assert-NoIndexMask {
    # assume-unchanged (h) and skip-worktree (S) make git report a clean tree
    # while the file on disk differs from the index — the build would compile
    # content that neither git status nor the source scan ever sees.
    #
    # Checked BEFORE and AFTER the build. Before-only was not enough: the flag
    # can be set mid-build, and from then on `git status --porcelain` stays
    # empty no matter how the file is edited, so the post-build status check
    # cannot see it either.
    $entries = & git -C $RepoRoot ls-files -v
    if ($LASTEXITCODE -ne 0) { FailExit "git ls-files -v failed; refusing to build" }
    $masked = @($entries | Where-Object { $_ -cmatch '^[a-z]' -or $_ -cmatch '^S ' })
    if ($masked.Count -gt 0) {
        $masked | ForEach-Object { Write-Output ("      " + $_) }
        FailExit "Tracked files are marked assume-unchanged/skip-worktree; git cannot vouch for their contents. Clear with: git update-index --no-assume-unchanged --no-skip-worktree <path>"
    }
}

Step "Verifying working tree is clean"
# The build reads the WORKING TREE (npm/cargo/PyInstaller all compile what is on
# disk), but the manifest records `git rev-parse HEAD`. With uncommitted edits
# those two describe different code, and the manifest silently vouches for a
# commit that was never what shipped.
#
# Untracked files matter just as much and are easy to miss: `git ls-files` does
# not see them, so the source scan skips them entirely — yet PyInstaller
# resolves the sidecar's dependency graph from the repo root, so an untracked
# top-level module CAN be pulled into sidecar.exe. Scanning "every tracked
# file" is not the same as scanning every build input.
$BuildStartHead = (& git -C $RepoRoot rev-parse HEAD).Trim()
if ($LASTEXITCODE -ne 0) { FailExit "git rev-parse HEAD failed; refusing to build" }
# --untracked-files=all explicitly: `status.showUntrackedFiles=no` in any
# config layer would otherwise hide untracked files entirely, and untracked
# top-level modules CAN be pulled into sidecar.exe by PyInstaller.
$treeStatus = & git -C $RepoRoot status --porcelain --untracked-files=all
if ($LASTEXITCODE -ne 0) { FailExit "git status failed (exit $LASTEXITCODE); refusing to build" }
Assert-NoIndexMask

if ($treeStatus) {
    Write-Output "    Working tree is not clean:"
    $treeStatus | ForEach-Object { Write-Output ("      " + $_) }
    FailExit "Refusing to build: commit or stash everything first, so git_commit describes what actually ships."
}
Ok "Working tree clean (tracked + untracked)"

Step "Preparing release output directory"
if (-not (Test-Path $ReleaseOutDir)) { New-Item -ItemType Directory -Force -Path $ReleaseOutDir | Out-Null }
# Clean previous run's artifacts under release/ (zip, sums, manifest, staging).
# We do NOT touch anything outside release/.
Get-ChildItem -Path $ReleaseOutDir -File -ErrorAction SilentlyContinue |
    Where-Object {
        $_.Extension -in @(".zip", ".msi", ".exe") `
            -or $_.Name -eq "SHA256SUMS.txt" `
            -or $_.Name -eq "release-manifest.json"
    } |
    Remove-Item -Force
if (Test-Path $StagingDir) { Remove-Item $StagingDir -Recurse -Force }
Ok ("Output dir: " + $ReleaseOutDir)

# ---------------------------------------------------------------------------
# Step 1: Build sidecar.exe via PyInstaller
# ---------------------------------------------------------------------------
Step "Building sidecar.exe (npm run sidecar:build)"
Push-Location $AppDir
try {
    & npm run sidecar:build
    if ($LASTEXITCODE -ne 0) { FailExit "npm run sidecar:build exited with code $LASTEXITCODE" }
} finally {
    Pop-Location
}
if (-not (Test-Path $SidecarSource)) {
    FailExit "sidecar.exe not produced at expected path: $SidecarSource"
}
Ok ("sidecar.exe at " + $SidecarSource)

# ---------------------------------------------------------------------------
# Step 2 + 3: Build frontend + Rust release exe via Tauri CLI.
#
# Plain `cargo build --release` doesn't pass the `tauri/custom-protocol`
# feature flag, so the resulting binary still tries to load from
# devUrl (http://localhost:1420) instead of the embedded dist/. Going
# through `tauri build --no-bundle` handles three things in one call:
#   - runs beforeBuildCommand (= `npm run build`) for fresh dist/
#   - enables tauri/custom-protocol so the release binary loads from
#     embedded assets
#   - skips MSI / NSIS bundling so no installer artifacts leak in
# ---------------------------------------------------------------------------
Step "Building Rust release binary (npx tauri build --no-bundle)"
# Scrub the build-host user path out of the binary. Rust's `file!()`
# macro and panic strings bake the absolute path of every compiled
# source file into the output, so without remapping the user's
# Windows username + .cargo / project layout would be visible to
# anyone strings(1)-ing the exe. `--remap-path-prefix` rewrites
# those embedded paths at compile time. Three remaps cover the
# usual suspects:
#   - %USERPROFILE%\.cargo  → ~/.cargo            (dependency crates)
#   - %USERPROFILE%\.rustup → ~/.rustup           (stdlib sources)
#   - <repo root>           → <project>           (this project's own files)
# Note: changing RUSTFLAGS invalidates the entire build cache, so
# the first run after toggling this is a full cold compile
# (~3-5 min on a warm dependency tree).
$remapFlags = @(
    "--remap-path-prefix=$($env:USERPROFILE)\.cargo=~/.cargo",
    "--remap-path-prefix=$($env:USERPROFILE)\.rustup=~/.rustup",
    "--remap-path-prefix=$RepoRoot=<project>"
) -join ' '
Ok ("RUSTFLAGS scrub: " + $remapFlags)
$prevRustflags = $env:RUSTFLAGS
$env:RUSTFLAGS = if ($prevRustflags) { "$prevRustflags $remapFlags" } else { $remapFlags }
Push-Location $AppDir
try {
    & npx tauri build --no-bundle
    if ($LASTEXITCODE -ne 0) { FailExit "tauri build exited with code $LASTEXITCODE" }
} finally {
    Pop-Location
    # Restore prior RUSTFLAGS so subsequent processes (other cargo
    # invocations in this shell session) aren't sticky-configured.
    $env:RUSTFLAGS = $prevRustflags
}
$MainExeSource = Join-Path $CargoOutDir "javdbmagnet.exe"
if (-not (Test-Path $MainExeSource)) { FailExit "javdbmagnet.exe missing: $MainExeSource" }
Ok ("javdbmagnet.exe at " + $MainExeSource)

# ---------------------------------------------------------------------------
# Step 4: Stage portable folder under release/JavDBMagnet/
# ---------------------------------------------------------------------------
Step "Staging portable folder"
New-Item -ItemType Directory -Force -Path $StagingDir | Out-Null

Copy-Item -LiteralPath $MainExeSource -Destination (Join-Path $StagingDir "javdbmagnet.exe") -Force
# Sidecar is named with target-triple in build/output; rename to plain
# sidecar.exe so users see one clear sibling file.
Copy-Item -LiteralPath $SidecarSource -Destination (Join-Path $StagingDir "sidecar.exe") -Force

$ReadmeContent = @"
JavDBMagnet $Version — Portable Edition
=======================================

USAGE
-----
雙擊 javdbmagnet.exe 即可啟動。**請保留 sidecar.exe 在同一個資料夾**，
它是 JavDB / Real-Debrid HTTP sidecar，缺一不可。

DATA LOCATIONS
--------------
Settings / pending:            %APPDATA%\JavDBMagnet\
Logs:                          %LOCALAPPDATA%\JavDBMagnet\logs\
RD API token:                  Windows Credential Manager (target: RD_API_TOKEN.JavDBMagnet)
JavDB cookies:                 Windows Credential Manager (target: JAVDB_COOKIES.JavDBMagnet)
115 cookies:                   Windows Credential Manager (target: P115_COOKIES.JavDBMagnet)

REMOVAL
-------
- 刪除這個 JavDBMagnet 資料夾即可移除程式本體（不會留 registry 殘渣）
- 想清掉個人資料：
    rmdir /s /q %APPDATA%\JavDBMagnet
    rmdir /s /q %LOCALAPPDATA%\JavDBMagnet
    cmdkey /delete:RD_API_TOKEN.JavDBMagnet
    cmdkey /delete:JAVDB_COOKIES.JavDBMagnet
    cmdkey /delete:P115_COOKIES.JavDBMagnet

SMARTSCREEN
-----------
首次啟動可能跳 SmartScreen 警告（未做 code signing）。比對 SHA256 後
按「更多資訊 → 仍要執行」即可。

LICENSE
-------
PolyForm Noncommercial 1.0.0（見 LICENSE.txt）：個人與非商業用途可免費使用；
商業用途需另行取得作者授權。第三方元件的授權見 THIRD_PARTY_NOTICES.txt。

詳見 repo 內 README.md / docs/troubleshooting/。
"@
Set-Content -Path (Join-Path $StagingDir "README.txt") -Value $ReadmeContent -Encoding utf8

# PolyForm 要求轉散佈時附上授權條款與 Required Notice；第三方元件（MIT／Apache／
# BSD 等）要求散佈二進位檔時附上原作者的版權與授權聲明。聲明由打包 sidecar 所用
# 的同一個 `python` 產生，列出的 Python 套件才會與 sidecar.exe 內容一致。
Copy-Item -LiteralPath (Join-Path $RepoRoot "LICENSE") -Destination (Join-Path $StagingDir "LICENSE.txt") -Force
& python (Join-Path $RepoRoot "scripts\gen_third_party_notices.py") (Join-Path $StagingDir "THIRD_PARTY_NOTICES.txt")
if ($LASTEXITCODE -ne 0) { FailExit "THIRD_PARTY_NOTICES.txt generation failed" }

$StagedFiles = Get-ChildItem $StagingDir -Recurse -File | Select-Object FullName, Length
Write-Host "    Staged files (" $StagedFiles.Count "):" -ForegroundColor Gray
$StagedFiles | ForEach-Object {
    $rel = $_.FullName.Substring($StagingDir.Length).TrimStart('\','/')
    Write-Host ("      {0,10} bytes  {1}" -f $_.Length, $rel) -ForegroundColor Gray
}

# ---------------------------------------------------------------------------
# Step 5: Audit staging folder — strict whitelist
# ---------------------------------------------------------------------------
Step "Auditing portable folder (whitelist)"
$AllowedNames = @('javdbmagnet.exe', 'sidecar.exe', 'README.txt', 'LICENSE.txt', 'THIRD_PARTY_NOTICES.txt')
# Explicitly verify none of the forbidden names slipped in even if the
# whitelist somehow expanded.
$ForbiddenNames = @('.env','.gitignore','cookies.txt','pending_torrents.json','magnet.txt')
$StagingViolations = @()
foreach ($f in $StagedFiles) {
    $rel = $f.FullName.Substring($StagingDir.Length).TrimStart('\','/')
    $leaf = Split-Path $f.FullName -Leaf
    # No subdirectories allowed.
    if ($rel -match '[\\/]') {
        $StagingViolations += "subdir entry: $rel"
        continue
    }
    if ($AllowedNames -notcontains $leaf) {
        $StagingViolations += "unexpected file: $rel"
    }
    if ($ForbiddenNames -contains $leaf) { $StagingViolations += "forbidden: $leaf" }
    if ($leaf -like '.env.*' -or $leaf -like '*.log' -or $leaf -like '*.token' -or $leaf -like '*.spec') {
        $StagingViolations += "forbidden pattern: $leaf"
    }
}
if ($StagingViolations.Count -gt 0) {
    Write-Host "    Staging violations:" -ForegroundColor Red
    $StagingViolations | ForEach-Object { Write-Host ("      " + $_) -ForegroundColor Red }
    FailExit "Portable folder audit failed"
}
Ok "Portable folder contains only allowed artifacts"

# ---------------------------------------------------------------------------
# Step 6: Binary content scan — secrets must NOT be baked in
# ---------------------------------------------------------------------------
Invoke-BinarySecretScan -Targets @(
    (Join-Path $StagingDir "javdbmagnet.exe"),
    (Join-Path $StagingDir "sidecar.exe")
)
Invoke-SourceSecretScan

# ---------------------------------------------------------------------------
# Step 8: Compress staging dir to release/JavDBMagnet_<v>_portable.zip
# ---------------------------------------------------------------------------
Step "Creating portable zip"
if (Test-Path $ZipPath) { Remove-Item $ZipPath -Force }
# Pass the directory itself (not its contents) so the zip root is
# "JavDBMagnet/<files>", matching the spec.
Compress-Archive -Path $StagingDir -DestinationPath $ZipPath -CompressionLevel Optimal
if (-not (Test-Path $ZipPath)) { FailExit "Compress-Archive did not produce $ZipPath" }
Ok ("Wrote " + $ZipPath)

# ---------------------------------------------------------------------------
# Step 9: SHA256 for zip + 2 exes
# ---------------------------------------------------------------------------
Step "Computing SHA256"
$HashTargets = @(
    @{ label = "portable.zip"; path = $ZipPath },
    @{ label = "exe.app";      path = (Join-Path $StagingDir "javdbmagnet.exe") },
    @{ label = "exe.sidecar";  path = (Join-Path $StagingDir "sidecar.exe") }
)
$Hashes = @{}
foreach ($t in $HashTargets) {
    $h = ((Get-FileHash -Path $t.path -Algorithm SHA256).Hash)
    $size = (Get-Item $t.path).Length
    $Hashes[$t.label] = @{ path = $t.path; sha256 = $h; bytes = $size }
    Write-Host ("    {0,-13} {1}  ({2:N0} bytes)  {3}" -f $t.label, $h, $size, (Split-Path $t.path -Leaf)) -ForegroundColor Gray
}

# ---------------------------------------------------------------------------
# Step 10: Write SHA256SUMS.txt + manifest
# ---------------------------------------------------------------------------
Step "Writing release manifest"
$SumsPath = Join-Path $ReleaseOutDir "SHA256SUMS.txt"
$sumsLines = $HashTargets | ForEach-Object {
    $h = $Hashes[$_.label]
    "$($h.sha256)  $(Split-Path $h.path -Leaf)"
}
Set-Content -Path $SumsPath -Value $sumsLines -Encoding utf8
Ok ("Wrote " + $SumsPath)

# Re-verify the snapshot. The clean-tree assertion at Step 0 is minutes old by
# now: PyInstaller, cargo and the two scans all ran in between, and any edit or
# checkout during that window would leave the manifest vouching for a commit
# that is not what was compiled and scanned. Checking only at the start, then
# hardcoding `working_tree_clean = true`, would make the field an assertion
# about the past rather than about the artifact.
Step "Re-verifying source snapshot after build"
$ManifestPath = Join-Path $ReleaseOutDir "release-manifest.json"
$gitCommit = (& git -C $RepoRoot rev-parse HEAD).Trim()
if ($LASTEXITCODE -ne 0) { FailExit "git rev-parse HEAD failed after build" }
if ($gitCommit -ne $BuildStartHead) {
    FailExit ("HEAD moved during the build (" + $BuildStartHead + " -> " + $gitCommit + "); the artifacts do not match either commit.")
}
$treeStatusAfter = & git -C $RepoRoot status --porcelain --untracked-files=all
if ($LASTEXITCODE -ne 0) { FailExit "git status failed after build" }
Assert-NoIndexMask
if ($treeStatusAfter) {
    $treeStatusAfter | ForEach-Object { Write-Output ("      " + $_) }
    FailExit "Working tree changed during the build; the scanned source is not what shipped."
}
Ok ("Snapshot unchanged through build: " + $gitCommit)
$manifest = [ordered]@{
    name        = $pkgJson.name
    version     = $Version
    git_commit  = $gitCommit
    built_at    = (Get-Date).ToUniversalTime().ToString("o")
    bundle      = "portable-zip"
    artifacts   = @(
        $HashTargets | ForEach-Object {
            $h = $Hashes[$_.label]
            [ordered]@{
                label      = $_.label
                name       = (Split-Path $h.path -Leaf)
                sha256     = $h.sha256
                size_bytes = $h.bytes
            }
        }
    )
    audit       = @{
        portable_forbidden_files = 0
        binary_secret_hits       = $BinaryHitCount
        source_secret_hits       = $SourceHits.Count
        # Denominators, so `source_secret_hits: 0` is interpretable: without
        # them a scan that covered nothing is indistinguishable from one that
        # covered the whole repo and found nothing. `eligible` vs `scanned`
        # must be equal — a gap means files were dropped.
        source_files_eligible    = $SourceEligible
        source_files_scanned     = $SourceScanned
        source_allowlisted_hits  = $SourceAllowed
        # Checked before the build and re-checked after it. This does NOT prove
        # the compiler observed exactly this snapshot: an edit made and reverted
        # mid-build leaves both checks clean while an artifact was produced from
        # transient source. The field is named for what is actually verified.
        # Proving the stronger property requires building from an immutable
        # checkout (git archive / a throwaway worktree), which this pipeline
        # does not yet do.
        working_tree_clean       = $true
        source_snapshot_verified = "pre_and_post_build_clean"
    }
    signing     = @{
        requested = ($env:SIGN -eq "1")
        performed = $false
    }
}
$manifestJson = $manifest | ConvertTo-Json -Depth 6
Set-Content -Path $ManifestPath -Value $manifestJson -Encoding utf8
Ok ("Wrote " + $ManifestPath)

# ---------------------------------------------------------------------------
# Step 11: Final summary
# ---------------------------------------------------------------------------
if ($env:SIGN -eq "1") {
    Warn "SIGN=1 placeholder — code signing is not implemented in this script."
    Warn "Wire your signtool / osslsigncode call here once you have a cert."
}

Write-Host ""
Write-Host "==> RELEASE READY (portable)" -ForegroundColor Green
Write-Host ("    Portable zip   : " + $ZipPath) -ForegroundColor Green
Write-Host ("    javdbmagnet.exe: " + (Join-Path $StagingDir "javdbmagnet.exe")) -ForegroundColor Green
Write-Host ("    sidecar.exe    : " + (Join-Path $StagingDir "sidecar.exe")) -ForegroundColor Green
Write-Host ("    SHA256SUMS     : " + $SumsPath) -ForegroundColor Green
Write-Host ("    Manifest       : " + $ManifestPath) -ForegroundColor Green
Write-Host ""
exit 0
