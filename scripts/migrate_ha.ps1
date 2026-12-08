param(
    [string]$HostName = "",
    [switch]$Apply,
    [switch]$NoCheck
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$Py = "$Root\.venv-win\Scripts\python.exe"
if (-not (Test-Path $Py)) { $Py = "python" }

$pyArgs = @("$PSScriptRoot\migrate_ha.py")
if ($HostName) { $pyArgs += @("--host", $HostName) }
if ($Apply) { $pyArgs += "--apply" }
if ($NoCheck) { $pyArgs += "--no-check" }

& $Py @pyArgs
exit $LASTEXITCODE
