<#
.SYNOPSIS
    Localhost-only Windows Ambient Resonance Bridge for AstrBot Cat Companion.
.DESCRIPTION
    Sends lightweight, privacy-safe desktop presence signals (idle seconds,
    coarse foreground app category, and optional Windows media title/artist)
    to the local AstrBot plugin endpoint using X-Ambient-Token and Dashboard JWT
    (Authorization: Bearer).
    Never captures screenshots, never logs keystrokes, and never sends raw
    window titles or file paths.
#>
[CmdletBinding()]
param(
    [string]$BaseUrl = "http://127.0.0.1:6185",
    [string]$Token = $env:ASTRBOT_AMBIENT_TOKEN,
    [string]$DashboardToken = $env:ASTRBOT_DASHBOARD_TOKEN,
    [int]$IntervalSeconds = 15,
    [switch]$Once
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($Token)) {
    Write-Error "Missing ambient token. Set `$env:ASTRBOT_AMBIENT_TOKEN or pass -Token."
    exit 1
}

if ([string]::IsNullOrWhiteSpace($DashboardToken)) {
    Write-Error "Missing dashboard JWT token. Set `$env:ASTRBOT_DASHBOARD_TOKEN or pass -DashboardToken."
    exit 1
}

$uri = [System.Uri]$BaseUrl
if ($uri.Host -notin @("127.0.0.1", "localhost", "::1")) {
    Write-Error "Ambient bridge only allows localhost endpoints (got $($uri.Host))."
    exit 1
}

$baseTrimmed = $BaseUrl.TrimEnd("/")
if ($baseTrimmed.EndsWith("/api/plug", [System.StringComparison]::OrdinalIgnoreCase)) {
    $endpoint = "$baseTrimmed/astrbot_plugin_cat_companion/page/ambient/signal"
} else {
    $endpoint = "$baseTrimmed/api/plug/astrbot_plugin_cat_companion/page/ambient/signal"
}
$ttl = [Math]::Max(30, [Math]::Min(300, $IntervalSeconds * 4))

Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;

public static class AstrBotAmbientNative {
    [StructLayout(LayoutKind.Sequential)]
    public struct LASTINPUTINFO {
        public uint cbSize;
        public uint dwTime;
    }

    [DllImport("user32.dll")]
    public static extern bool GetLastInputInfo(ref LASTINPUTINFO plii);

    [DllImport("user32.dll")]
    public static extern IntPtr GetForegroundWindow();

    [DllImport("user32.dll")]
    public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);

    public static int GetIdleSeconds() {
        LASTINPUTINFO info = new LASTINPUTINFO();
        info.cbSize = (uint)Marshal.SizeOf(info);
        if (!GetLastInputInfo(ref info)) return 0;
        uint elapsedMs = unchecked((uint)Environment.TickCount - info.dwTime);
        return (int)(elapsedMs / 1000);
    }

    public static int GetForegroundPid() {
        IntPtr hwnd = GetForegroundWindow();
        if (hwnd == IntPtr.Zero) return 0;
        uint pid = 0;
        GetWindowThreadProcessId(hwnd, out pid);
        return (int)pid;
    }
}
"@ -ErrorAction SilentlyContinue

$categoryMap = @{
    "code"            = @{ process_family = "editor"; category = "coding"; label = "写代码" }
    "cursor"          = @{ process_family = "editor"; category = "coding"; label = "写代码" }
    "antigravity"     = @{ process_family = "editor"; category = "coding"; label = "写代码" }
    "devenv"          = @{ process_family = "editor"; category = "coding"; label = "写代码" }
    "pycharm64"       = @{ process_family = "editor"; category = "coding"; label = "写代码" }
    "idea64"          = @{ process_family = "editor"; category = "coding"; label = "写代码" }
    "windowsterminal" = @{ process_family = "terminal"; category = "coding"; label = "终端开发" }
    "powershell"      = @{ process_family = "terminal"; category = "coding"; label = "终端开发" }
    "pwsh"            = @{ process_family = "terminal"; category = "coding"; label = "终端开发" }
    "msedge"          = @{ process_family = "browser"; category = "browsing"; label = "浏览网页" }
    "chrome"          = @{ process_family = "browser"; category = "browsing"; label = "浏览网页" }
    "firefox"         = @{ process_family = "browser"; category = "browsing"; label = "浏览网页" }
    "qq"              = @{ process_family = "chat"; category = "chat"; label = "聊天" }
    "wechat"          = @{ process_family = "chat"; category = "chat"; label = "聊天" }
    "weixin"          = @{ process_family = "chat"; category = "chat"; label = "聊天" }
    "cloudmusic"      = @{ process_family = "media"; category = "media"; label = "听音乐" }
    "qqmusic"         = @{ process_family = "media"; category = "media"; label = "听音乐" }
    "spotify"         = @{ process_family = "media"; category = "media"; label = "听音乐" }
    "potplayermini64" = @{ process_family = "media"; category = "media"; label = "看视频" }
    "vlc"             = @{ process_family = "media"; category = "media"; label = "看视频" }
    "bilibili"        = @{ process_family = "media"; category = "media"; label = "刷视频" }
    "steam"           = @{ process_family = "game"; category = "gaming"; label = "玩游戏" }
    "endfield"        = @{ process_family = "game"; category = "gaming"; label = "玩终末地" }
    "re4"             = @{ process_family = "game"; category = "gaming"; label = "玩游戏" }
    "obsidian"        = @{ process_family = "office"; category = "reading"; label = "记笔记" }
    "notion"          = @{ process_family = "office"; category = "reading"; label = "记笔记" }
    "winword"         = @{ process_family = "office"; category = "office"; label = "写文档" }
    "wps"             = @{ process_family = "office"; category = "office"; label = "看文档" }
}

function Send-Signal {
    param([string]$Type, [hashtable]$Value)
    $body = @{ type = $Type; value = $Value; ttl = $ttl } | ConvertTo-Json -Depth 5 -Compress
    $headers = @{
        "X-Ambient-Token" = $Token
        "Authorization"   = "Bearer $DashboardToken"
    }
    try {
        Invoke-RestMethod -Uri $endpoint -Method Post -Headers $headers -ContentType "application/json; charset=utf-8" -Body ([System.Text.Encoding]::UTF8.GetBytes($body)) -TimeoutSec 5 | Out-Null
    } catch {
        Write-Warning "Ambient signal ($Type) failed: $($_.Exception.Message)"
    }
}

function Get-ForegroundCategory {
    try {
        $pidVal = [AstrBotAmbientNative]::GetForegroundPid()
        if ($pidVal -le 0) { return $null }
        $proc = Get-Process -Id $pidVal -ErrorAction SilentlyContinue
        if (-not $proc) { return $null }
        $name = $proc.ProcessName.ToLowerInvariant()
        if ($categoryMap.ContainsKey($name)) {
            return $categoryMap[$name]
        }
        return @{ process_family = "other"; category = "desktop"; label = "使用电脑" }
    } catch {
        return $null
    }
}

function Get-CurrentMedia {
    try {
        Add-Type -AssemblyName System.Runtime.WindowsRuntime -ErrorAction Stop
        $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
            $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
        })[0]
        $mgrType = [Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager, Windows.Media.Control, ContentType = WindowsRuntime]
        $mgrOp = $mgrType::RequestAsync()
        $mgrTask = $asTaskGeneric.MakeGenericMethod($mgrType).Invoke($null, @($mgrOp))
        $mgrTask.Wait(2000) | Out-Null
        $mgr = $mgrTask.Result
        if (-not $mgr) { return $null }
        $session = $mgr.GetCurrentSession()
        if (-not $session) { return $null }
        $pb = $session.GetPlaybackInfo()
        if ($pb -and $pb.PlaybackStatus.ToString() -ne "Playing") { return $null }
        $propsType = [Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties, Windows.Media.Control, ContentType = WindowsRuntime]
        $propsOp = $session.TryGetMediaPropertiesAsync()
        $propsTask = $asTaskGeneric.MakeGenericMethod($propsType).Invoke($null, @($propsOp))
        $propsTask.Wait(2000) | Out-Null
        $props = $propsTask.Result
        if ($props -and -not [string]::IsNullOrWhiteSpace($props.Title)) {
            return @{
                title  = [string]$props.Title
                artist = [string]$props.Artist
                status = "playing"
            }
        }
    } catch {
        return $null
    }
    return $null
}

Write-Host "AstrBot Ambient Bridge running -> $endpoint (interval=${IntervalSeconds}s, Ctrl+C to stop)"
while ($true) {
    $rawIdle = [AstrBotAmbientNative]::GetIdleSeconds()
    $idleSec = [int]([Math]::Floor($rawIdle / 15) * 15)
    $pState = $(if ($idleSec -lt 180) { "active" } else { "away" })
    Send-Signal -Type "presence" -Value @{ state = $pState; status = $pState; idle_seconds = $idleSec }
    Send-Signal -Type "idle" -Value @{ bucket_seconds = 15; idle_seconds = $idleSec; away = ($idleSec -ge 180) }
    $fg = Get-ForegroundCategory
    if ($fg) {
        Send-Signal -Type "foreground" -Value $fg
    }
    $media = Get-CurrentMedia
    if ($media) {
        Send-Signal -Type "media" -Value $media
    }
    if ($Once) { break }
    Start-Sleep -Seconds ([Math]::Max(5, $IntervalSeconds))
}
