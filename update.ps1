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
    [switch]$Force,
    [switch]$Rollback,
    [switch]$SchannelNoRevoke
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Split-Path -Parent $MyInvocation.MyCommand.Path)).Path
Set-Location $RepoRoot

function Invoke-Git {
    param(
        [Parameter(Mandatory = $true)]
        [string[]]$Args,
        [switch]$AllowNetworkHints,
        [switch]$Quiet
    )
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $output = & git @Args 2>&1
        $exitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }

    $lines = @($output | ForEach-Object { "$_" })
    if (-not $Quiet -and $lines.Count -gt 0) {
        $lines | ForEach-Object { Write-Host $_ }
    }

    if ($exitCode -ne 0) {
        $joined = ($lines -join "`n")
        if ($AllowNetworkHints -and $joined -match '(?i)(schannel|revocation|CRYPT_E_NO_REVOCATION_CHECK|SSL|TLS|timed out|Failed to connect|Could not resolve host|Connection reset|Recv failure)') {
            Write-Host "" -ForegroundColor Yellow
            Write-Host "[AstrBot-Iris] 网络或 TLS 校验异常，排查建议：" -ForegroundColor Yellow
            Write-Host "  1. 若提示 schannel/revocation（证书吊销检查失败），请加参数重试：" -ForegroundColor Yellow
            Write-Host "     powershell -ExecutionPolicy Bypass -File .\update.ps1 -SchannelNoRevoke" -ForegroundColor Cyan
            Write-Host "  2. 若连接超时或无法解析主机，请先配置代理环境变量后重试，例如：" -ForegroundColor Yellow
            Write-Host "     `$env:HTTPS_PROXY='http://127.0.0.1:7890'; .\update.ps1" -ForegroundColor Cyan
            Write-Host "" -ForegroundColor Yellow
        }
        throw "Git 命令执行失败 (退出码 $exitCode): git $($Args -join ' ')"
    }
    return $lines
}

function Assert-NotReparsePoint {
    param([Parameter(Mandatory = $true)][string]$Path)
    if (Test-Path -LiteralPath $Path) {
        $item = Get-Item -LiteralPath $Path -Force
        if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "[AstrBot-Iris] 安全拦截：检测到 $Path 是符号链接/NTFS Junction (ReparsePoint)，已中止操作以防止穿透删除！"
        }
    }
}

function Assert-NoRunningAstrBot {
    param([Parameter(Mandatory = $true)][string]$RootPath)
    $needle = $RootPath.TrimEnd('\', '/').ToLowerInvariant()
    $needleSlash = $needle.Replace('\', '/')
    try {
        $procs = Get-CimInstance Win32_Process -Filter "Name LIKE 'python%.exe' OR Name LIKE 'astrbot%.exe'" -ErrorAction Stop
    } catch {
        Write-Host "[AstrBot-Iris] 警告：无法枚举进程列表（$($_.Exception.Message)），请自行确认已在 Launcher 停止 AstrBot。" -ForegroundColor Yellow
        return
    }
    $hits = @()
    foreach ($proc in $procs) {
        if ($proc.ProcessId -eq $PID) { continue }
        $cmd = [string]$proc.CommandLine
        if (-not $cmd) { continue }
        $cmdLower = $cmd.ToLowerInvariant()
        if ($cmdLower.Contains($needle) -or $cmdLower.Contains($needleSlash)) {
            $hits += $proc
        }
    }
    if ($hits.Count -gt 0) {
        Write-Host "[AstrBot-Iris] 检测到本目录仍有运行中的 AstrBot/Python 进程：" -ForegroundColor Red
        foreach ($h in $hits) {
            Write-Host "  PID=$($h.ProcessId) Name=$($h.Name)" -ForegroundColor Red
        }
        throw "请先在 AstrBot Launcher 中停止正在运行的 AstrBot，再重新执行更新脚本。"
    }
}

function Sync-IrisDashboardDist {
    param([Parameter(Mandatory = $true)][string]$RootPath)
    $bundledDist = Join-Path $RootPath "astrbot\dashboard\dist"
    if (-not (Test-Path -LiteralPath (Join-Path $bundledDist "index.html"))) {
        Write-Host "[AstrBot-Iris] 未发现预编译 astrbot/dashboard/dist/index.html，跳过 WebUI 同步。" -ForegroundColor Yellow
        return
    }

    Write-Host "[AstrBot-Iris] Syncing prebuilt Iris Dashboard -> data/dist (atomic swap)..." -ForegroundColor Cyan
    $dataDir = Join-Path $RootPath "data"
    $userDist = Join-Path $dataDir "dist"
    $staging = Join-Path $dataDir ".dist-update-staging"
    $backup = Join-Path $dataDir ".dist-backup"

    Assert-NotReparsePoint $dataDir
    if (-not (Test-Path -LiteralPath $dataDir)) {
        New-Item -ItemType Directory -Path $dataDir | Out-Null
    }
    Assert-NotReparsePoint $userDist
    Assert-NotReparsePoint $staging
    Assert-NotReparsePoint $backup

    if (Test-Path -LiteralPath $staging) {
        Remove-Item -LiteralPath $staging -Recurse -Force
    }
    if (Test-Path -LiteralPath $backup) {
        Remove-Item -LiteralPath $backup -Recurse -Force
    }

    Copy-Item -LiteralPath $bundledDist -Destination $staging -Recurse -Force

    $movedOld = $false
    try {
        if (Test-Path -LiteralPath $userDist) {
            Move-Item -LiteralPath $userDist -Destination $backup -Force
            $movedOld = $true
        }
        Move-Item -LiteralPath $staging -Destination $userDist -Force
        if (Test-Path -LiteralPath $backup) {
            Remove-Item -LiteralPath $backup -Recurse -Force
        }
    } catch {
        $applyErr = $_
        if ($movedOld -and (Test-Path -LiteralPath $backup) -and -not (Test-Path -LiteralPath $userDist)) {
            try {
                Move-Item -LiteralPath $backup -Destination $userDist -Force
                Write-Host "[AstrBot-Iris] 已自动回滚旧版 data/dist。" -ForegroundColor Yellow
            } catch {
                Write-Host "[AstrBot-Iris] 严重警告：回滚失败，请手动将 data/.dist-backup 恢复为 data/dist。" -ForegroundColor Red
            }
        }
        if (Test-Path -LiteralPath $staging) {
            Remove-Item -LiteralPath $staging -Recurse -Force -ErrorAction SilentlyContinue
        }
        throw $applyErr
    }
}

Write-Host "[AstrBot-Iris] Checking repository status..." -ForegroundColor Cyan

# 1. Repository sentinel check (protects against running in wrong folder)
if (-not (Test-Path -LiteralPath (Join-Path $RepoRoot "pyproject.toml")) -or
    -not (Test-Path -LiteralPath (Join-Path $RepoRoot "astrbot\core\companion"))) {
    throw "仓库哨兵校验失败：当前目录 ($RepoRoot) 缺少 pyproject.toml 或 astrbot/core/companion，已中止。"
}

# 2. Git worktree check (supports both standard clones and git worktrees)
$inWorkTree = (Invoke-Git -Args @("rev-parse", "--is-inside-work-tree") -Quiet) -join ""
if ($inWorkTree.Trim() -ne "true") {
    throw "当前目录不是有效的 Git 工作树。请先克隆 AstrBot-Iris 的 release 分支。"
}

# 3. Stop-first guard for active python/astrbot processes
Assert-NoRunningAstrBot -RootPath $RepoRoot

$lastGoodFile = Join-Path $RepoRoot ".iris-last-good-rev"
$prevRev = ((Invoke-Git -Args @("rev-parse", "HEAD") -Quiet) -join "").Trim()

# 4. Dirty check (unless -Force)
$dirty = Invoke-Git -Args @("status", "--porcelain", "--untracked-files=no") -Quiet
if ($dirty -and -not $Force) {
    Write-Host "[AstrBot-Iris] 检测到本地已跟踪文件存在修改：" -ForegroundColor Yellow
    $dirty | ForEach-Object { Write-Host "  $_" }
    throw "为保护本地改动已中止。如需强制覆盖已跟踪文件，请加 -Force 参数重试。"
}

# 5. Rollback mode
if ($Rollback) {
    if (-not (Test-Path -LiteralPath $lastGoodFile)) {
        throw "未找到 .iris-last-good-rev 记录文件，无法执行回滚。"
    }
    $targetRev = (Get-Content -LiteralPath $lastGoodFile -Raw).Trim()
    if (-not $targetRev) {
        throw ".iris-last-good-rev 内容为空，无法执行回滚。"
    }
    Invoke-Git -Args @("cat-file", "-e", "${targetRev}^{commit}") -Quiet | Out-Null
    Write-Host "[AstrBot-Iris] Rolling back to $targetRev..." -ForegroundColor Yellow
    Invoke-Git -Args @("reset", "--hard", $targetRev) | Out-Null
    Sync-IrisDashboardDist -RootPath $RepoRoot
    $shortRev = ((Invoke-Git -Args @("rev-parse", "--short", "HEAD") -Quiet) -join "").Trim()
    Write-Host "[AstrBot-Iris] 已回滚至 $shortRev。你的个人 data/ 配置与数据库未被触碰。" -ForegroundColor Green
    exit 0
}

# 6. Fetch & update
$gitNetPrefix = @()
if ($SchannelNoRevoke) {
    Write-Host "[AstrBot-Iris] 已启用 -SchannelNoRevoke (http.schannelCheckRevoke=false)。" -ForegroundColor Yellow
    $gitNetPrefix = @("-c", "http.schannelCheckRevoke=false")
}

$currentBranch = ((Invoke-Git -Args @("rev-parse", "--abbrev-ref", "HEAD") -Quiet) -join "").Trim()
$fetchRefspec = "+refs/heads/${Branch}:refs/remotes/${Remote}/${Branch}"
if ($Force) {
    Write-Host "[AstrBot-Iris] Fetching $Remote/$Branch..." -ForegroundColor Cyan
    Invoke-Git -Args ($gitNetPrefix + @("fetch", $Remote, $fetchRefspec, "--depth=1")) -AllowNetworkHints | Out-Null
    Invoke-Git -Args @("checkout", "-f", "-B", $Branch, "$Remote/$Branch") | Out-Null
    Invoke-Git -Args @("reset", "--hard", "$Remote/$Branch") | Out-Null
} elseif ($currentBranch -ne $Branch) {
    Write-Host "[AstrBot-Iris] Fetching $Remote/$Branch..." -ForegroundColor Cyan
    Invoke-Git -Args ($gitNetPrefix + @("fetch", $Remote, $fetchRefspec, "--depth=1")) -AllowNetworkHints | Out-Null
    Invoke-Git -Args @("checkout", "-B", $Branch, "$Remote/$Branch") | Out-Null
} else {
    Write-Host "[AstrBot-Iris] Pulling $Remote/$Branch (fast-forward only)..." -ForegroundColor Cyan
    Invoke-Git -Args ($gitNetPrefix + @("pull", "--ff-only", $Remote, $Branch)) -AllowNetworkHints | Out-Null
}

# 7. Two-phase atomic WebUI dist swap
Sync-IrisDashboardDist -RootPath $RepoRoot

# 8. Save rollback anchor if HEAD changed
$newRev = ((Invoke-Git -Args @("rev-parse", "HEAD") -Quiet) -join "").Trim()
if ($prevRev -and $newRev -and ($prevRev -ne $newRev)) {
    [System.IO.File]::WriteAllText($lastGoodFile, "$prevRev`n", (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "[AstrBot-Iris] 已记录回滚锚点 (.iris-last-good-rev): $($prevRev.Substring(0, [Math]::Min(7, $prevRev.Length)))" -ForegroundColor DarkCyan
}

$shortNewRev = ((Invoke-Git -Args @("rev-parse", "--short", "HEAD") -Quiet) -join "").Trim()
Write-Host "[AstrBot-Iris] 已成功更新至 $Branch @ $shortNewRev。" -ForegroundColor Green
Write-Host "[AstrBot-Iris] data/cmd_config.json 与数据库等个人数据未被触碰，现在可在 Launcher 启动 AstrBot！" -ForegroundColor Green
