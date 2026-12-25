#Requires -Version 5.1
<#
.SYNOPSIS
    One-click updater for AstrBot-Iris (pulls prebuilt `release` branch and syncs WebUI dist).
.DESCRIPTION
    Safely updates code, bundled plugins, and prebuilt Dashboard assets without touching
    user runtime data (data/cmd_config.json, data/data_v4.db, data/companion_soul/, etc.).
    Please stop AstrBot in AstrBot Launcher before running this script.
#>
param(
    [string]$Remote = "origin",
    [string]$Branch = "release",
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $RepoRoot

Write-Host "[AstrBot-Iris] Checking repository status..." -ForegroundColor Cyan
if (-not (Test-Path ".git")) {
    throw "Current directory is not a Git repository. Please clone the 'release' branch first."
}

$dirty = git status --porcelain --untracked-files=no
if ($dirty -and -not $Force) {
    Write-Host "[AstrBot-Iris] Detected local tracked modifications:" -ForegroundColor Yellow
    $dirty | ForEach-Object { Write-Host "  $_" }
    throw "Aborting to protect local changes. Re-run with -Force to reset tracked files to $Remote/$Branch."
}

Write-Host "[AstrBot-Iris] Fetching $Remote/$Branch..." -ForegroundColor Cyan
git fetch $Remote $Branch --depth=1

if ($Force) {
    git checkout -B $Branch "$Remote/$Branch"
    git reset --hard "$Remote/$Branch"
} else {
    $currentBranch = (git rev-parse --abbrev-ref HEAD).Trim()
    if ($currentBranch -ne $Branch) {
        git checkout -B $Branch "$Remote/$Branch"
    } else {
        git pull --ff-only $Remote $Branch
    }
}

$bundledDist = Join-Path $RepoRoot "astrbot\dashboard\dist"
$userDist = Join-Path $RepoRoot "data\dist"
if (Test-Path (Join-Path $bundledDist "index.html")) {
    Write-Host "[AstrBot-Iris] Syncing prebuilt Iris Dashboard -> data/dist..." -ForegroundColor Cyan
    $dataDir = Join-Path $RepoRoot "data"
    if (-not (Test-Path $dataDir)) {
        New-Item -ItemType Directory -Path $dataDir | Out-Null
    }
    $staging = Join-Path $dataDir ".dist-update-staging"
    if (Test-Path $staging) { Remove-Item -Recurse -Force $staging }
    Copy-Item -Recurse -Force $bundledDist $staging
    if (Test-Path $userDist) { Remove-Item -Recurse -Force $userDist }
    Move-Item -Force $staging $userDist
}

$rev = (git rev-parse --short HEAD).Trim()
Write-Host "[AstrBot-Iris] Updated cleanly to $Branch @ $rev." -ForegroundColor Green
Write-Host "[AstrBot-Iris] Your data/cmd_config.json and databases were untouched. Start AstrBot via Launcher now!" -ForegroundColor Green
