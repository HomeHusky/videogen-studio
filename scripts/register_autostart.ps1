param(
  [string]$Name = "PC-Chinh-CLI",
  [ValidateSet("auto", "cli", "desktop")]
  [string]$Backend = "cli",
  [string]$CliModel = ""
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$scriptPath = Join-Path $root "scripts\run_daemon_forever.ps1"
$safeName = ($Name -replace '[^a-zA-Z0-9_-]', '_')
$taskName = "VideoGen-Agent-$safeName"

$psArgs = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$scriptPath`" -Name `"$Name`" -Backend $Backend"
if ($CliModel) { $psArgs += " -CliModel `"$CliModel`"" }

$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $psArgs -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet `
  -AllowStartIfOnBatteries `
  -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit ([TimeSpan]::Zero) `
  -RestartCount 999 `
  -RestartInterval (New-TimeSpan -Minutes 1) `
  -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Host "[VideoGen] Registered Scheduled Task '$taskName' for user '$env:USERNAME' (AtLogOn, hidden, auto-restart)." -ForegroundColor Green
Write-Host "Start immediately: Start-ScheduledTask -TaskName '$taskName'" -ForegroundColor Cyan
Write-Host "Remove task:       Unregister-ScheduledTask -TaskName '$taskName' -Confirm:`$false" -ForegroundColor DarkGray
