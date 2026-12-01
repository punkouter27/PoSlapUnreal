# Every check in one place. Run from the repo root:
#
#   powershell -ExecutionPolicy Bypass -File scripts\verify_all.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\verify_all.ps1 -Quick   # skip the CUDA env checks
#   powershell -ExecutionPolicy Bypass -File scripts\verify_all.ps1 -Unreal  # add the editor build + the UI test
#
# AGENTS.md: "no unit-test suite; these are the tests". This runs all of them and reports one summary.
# Nothing here assumes a drive letter, a temp folder or a working directory: every path is resolved from
# the script's own location, and every expectation is read from the same config the app reads.

[CmdletBinding()]
param(
    [switch]$Quick,     # skip the CUDA-only realism checks
    [switch]$Unreal,    # also build the editor and run the synthetic Unreal tests
    [switch]$SkipWeb    # skip the node checks (no node installed)
)

$ErrorActionPreference = "Continue"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
# Python runs through uv in a throwaway environment from tools\requirements.txt (no .venv in this repo).
$Req = Join-Path $Root "tools\requirements.txt"
function Invoke-Py { & uv run --no-project --python 3.12 --with-requirements $Req python @args }

$Results = @()
function Step($Name, $Script) {
    Write-Host ""
    Write-Host ("=" * 72) -ForegroundColor DarkGray
    Write-Host "  $Name" -ForegroundColor Cyan
    Write-Host ("=" * 72) -ForegroundColor DarkGray
    $out = & $Script 2>&1 | Out-String
    $code = $LASTEXITCODE
    Write-Host $out
    $script:Results += [pscustomobject]@{ Name = $Name; Code = $code }
    if ($code -ne 0) { Write-Host "  -> FAILED (exit $code)" -ForegroundColor Red }
    else { Write-Host "  -> PASS" -ForegroundColor Green }
}

# --- the CPU-only gates -------------------------------------------------------------------------
Step "Cards, models and packaged staging" { Invoke-Py (Join-Path $Root "tools\verify_cards.py") }
Step "The three engines agree on the shared numbers" { Invoke-Py (Join-Path $Root "tools\verify_constants.py") }
Step "Asset naming and folder conventions" { Invoke-Py (Join-Path $Root "scripts\check_naming.py") }
# item 29: a hand at 15 m/s (1.5 x the fastest slap) never passes through a face shape at the 5 ms step (physics 3)
Step "No tunnelling: hand vs face shapes at the 5 ms step" { Invoke-Py (Join-Path $Root "tools\physics_audit.py") tunnel --physics 3 }

# --- the browser engine -------------------------------------------------------------------------
if (-not $SkipWeb) {
    foreach ($p in @("gg", "kk", "gk")) {
        Step "Browser engine ($p)" { & node (Join-Path $Root "Web\check.mjs") $p }
    }
    Step "Live relay" { & node (Join-Path $Root "Web\live_check.mjs") }
    if (Test-Path (Join-Path $Root "Web\api_check.mjs")) {
        Step "Spectator API" { & node (Join-Path $Root "Web\api_check.mjs") }
    }
    Step "The web build" { Invoke-Py (Join-Path $Root "Web\build.py") }
}

# --- the CUDA-only gate -------------------------------------------------------------------------
# The realism gate runs the brains in the training envs, which live with the central trainer (the UNITE task folder in
# PoPunkouterSoftware, read by path, never copied): it runs only when that checkout sits beside this repo.
$Task = Join-Path (Split-Path -Parent $Root) "PoPunkouterSoftware\docs\unite\tasks\poslapunreal"
if (-not $Quick -and (Test-Path (Join-Path $Task "verify_realism.py"))) {
    Step "AI realism (needs CUDA; central trainer)" { Invoke-Py (Join-Path $Task "verify_realism.py") }
}

# --- the editor ---------------------------------------------------------------------------------
if ($Unreal) {
    $Editor = "C:\Program Files\Epic Games\UE_5.8\Engine\Build\BatchFiles\Build.bat"
    $Proj = Join-Path $Root "PoSlapUnreal.uproject"
    Step "Editor build" { & $Editor PoSlapUnrealEditor Win64 Development -Project="$Proj" -WaitMutex -NoHotReloadFromIDE }
    # The HUD's checks run from DrawHUD: they need a real renderer (under -nullrhi nothing draws and the test never starts).
    Step "The UI test" {
        $log = & "C:\Program Files\Epic Games\UE_5.8\Engine\Binaries\Win64\UnrealEditor-Cmd.exe" "$Proj" `
            -game -windowed -ResX=1600 -ResY=900 -SlapUiTest -unattended -nosplash -stdout 2>&1 | Out-String
        $log -split "`n" | Select-String -Pattern "LogSlap" | Select-Object -Last 40
        $global:LASTEXITCODE = if ($log -match "UI test PASS") { 0 } else { 1 }
    }
    # rendered too (no -nullrhi): Unreal tests run on a real RHI (D3D12), as the Po Game Standard asks
    # every PoSlap.* test: Showcase (overlay, idle demo, DataAssets), Elo (bout rating), Voice (synth + manifest)
    Step "PoSlap automation tests" {
        $log = & "C:\Program Files\Epic Games\UE_5.8\Engine\Binaries\Win64\UnrealEditor-Cmd.exe" "$Proj" `
            "-ExecCmds=Automation RunTests PoSlap;Quit" -unattended -nosplash -stdout 2>&1 | Out-String
        $log -split "`n" | Select-String -Pattern "Test Completed" | Select-Object -Last 10
        $global:LASTEXITCODE = if ($log -match "Result=\{Fail\}" -or $log -notmatch "Result=\{Success\}") { 1 } else { 0 }
    }
}

# --- the summary --------------------------------------------------------------------------------
Write-Host ""
Write-Host ("=" * 72) -ForegroundColor DarkGray
$Failed = $Results | Where-Object { $_.Code -ne 0 }
Write-Host "  SUMMARY"
Write-Host ("=" * 72) -ForegroundColor DarkGray
foreach ($r in $Results) {
    $mark = if ($r.Code -eq 0) { "PASS" } else { "FAIL" }
    $col = if ($r.Code -eq 0) { "Green" } else { "Red" }
    Write-Host ("  {0,-4}  {1}" -f $mark, $r.Name) -ForegroundColor $col
}
Write-Host ""
if ($Failed) {
    Write-Host "  $($Failed.Count) of $($Results.Count) checks FAILED." -ForegroundColor Red
    exit 1
}
Write-Host "  all $($Results.Count) checks passed." -ForegroundColor Green
exit 0
