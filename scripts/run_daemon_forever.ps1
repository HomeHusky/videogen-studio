param(
  [string]$Name = "PC-Chinh-CLI",
  [ValidateSet("auto", "cli", "desktop")]
  [string]$Backend = "cli",
  [string]$CliModel = ""
)

$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

# Ensure user-local agy & uv binaries are on PATH in non-interactive scheduled tasks
$extraPaths = @(
  (Join-Path $env:LOCALAPPDATA "agy\bin"),
  (Join-Path $env:USERPROFILE ".local\bin"),
  (Join-Path $env:USERPROFILE ".cargo\bin")
)
foreach ($p in $extraPaths) {
  if (Test-Path $p) { $env:Path = "$p;$env:Path" }
}

$logDir = Join-Path $root "data\agent_logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$safeName = ($Name -replace '[^a-zA-Z0-9_-]', '_')
$logFile = Join-Path $logDir "watchdog_$safeName.log"

while ($true) {
  $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
  Add-Content -Path $logFile -Value "[$ts] Starting agent_daemon (name=$Name, backend=$Backend, user=$env:USERNAME)"

  $uvArgs = @("run", "python", "-m", "app.agent_daemon", "--name", $Name, "--backend", $Backend)
  if ($CliModel) { $uvArgs += @("--cli-model", $CliModel) }

  try {
    & uv @uvArgs *>> $logFile
  } catch {
    $errTs = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -Path $logFile -Value "[$errTs] Crash: $($_.Exception.Message)"
  }

  # Trim log if > 2 MB
  if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 2MB)) {
    $tail = Get-Content $logFile -Tail 500
    Set-Content -Path $logFile -Value $tail
  }

  Start-Sleep -Seconds 5
}
