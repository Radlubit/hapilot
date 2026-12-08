param(
    [string]$HostName = "",
    [switch]$NoRestart
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$Py = "$Root\.venv-win\Scripts\python.exe"
if (-not (Test-Path $Py)) { $Py = "python" }

$pyArgs = @("$PSScriptRoot\deploy_ha.py")
if ($HostName) { $pyArgs += @("--host", $HostName) }
if ($NoRestart) { $pyArgs += "--no-restart" }

& $Py @pyArgs
exit $LASTEXITCODE
