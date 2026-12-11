param(
  [Parameter(Mandatory=$true)]
  [string]$Name,
  [ValidateSet("auto", "cli", "desktop")]
  [string]$Backend = "cli",
  [string]$CliModel = ""
)

$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)

# Ensure user-local agy CLI binary is on PATH when launched from secondary Windows user
$agyDir = Join-Path $env:LOCALAPPDATA "agy\bin"
if (Test-Path $agyDir) {
  $env:Path = "$agyDir;$env:Path"
}

if ($Backend -eq "cli" -and -not (Get-Command agy -ErrorAction SilentlyContinue)) {
  Write-Host "Chua thay `agy` CLI trong user '$env:USERNAME'. Cai dat bang lenh:" -ForegroundColor Yellow
  Write-Host "  irm https://antigravity.google/cli/install.ps1 | iex" -ForegroundColor Cyan
  Write-Host "Sau do chay `agy` 1 lan de dang nhap Google Account cua worker nay." -ForegroundColor Yellow
  exit 1
}

$argsList = @("run", "python", "-m", "app.agent_daemon", "--name", $Name, "--backend", $Backend)
if ($CliModel) {
  $argsList += @("--cli-model", $CliModel)
}

Write-Host "[VideoGen] Starting headless worker '$Name' (user=$env:USERNAME, backend=$Backend)..." -ForegroundColor Green
& uv @argsList
