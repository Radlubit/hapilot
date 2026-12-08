param(
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$Py = "$Root\.venv-win\Scripts\python.exe"
if (-not (Test-Path $Py)) { $Py = "python" }

$pyArgs = @("$PSScriptRoot\release.py")
if ($DryRun) { $pyArgs += "--dry-run" }

& $Py @pyArgs
exit $LASTEXITCODE
