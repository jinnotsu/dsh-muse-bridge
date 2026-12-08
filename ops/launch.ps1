# launch.ps1 — Windows launcher for DSH web inside WSL.
#
# Starts the web runtime hidden, waits for the token URL, opens the browser,
# and shows a message box on failure.
#
# MACHINE-SPECIFIC VALUES come from the environment contract, so this file is
# portable as committed:
#   - real environment variables win, then
#   - %LOCALAPPDATA%\DeepSeekHarness\.env (same KEY=VALUE format as the WSL
#     .env; copy it there, or set the variables in Windows),
#   - then defaults derived from the WSL side ($HOME), so a standard layout
#     needs no configuration at all.
# Variables read: DSH_BASE_URL, DSH_HOST, DSH_PORT, DSH_PROJECTS_DIR,
# DSH_TAILNET_HOST (required), DSH_WSL_LOG_DIR (optional: log directory on the
# Windows side; defaults to this script's directory).
# The WSL distribution is not hardcoded: wsl.exe without -d uses the default
# distribution, which is what the rest of this repo assumes too.

$ErrorActionPreference = 'SilentlyContinue'

$appDir = Join-Path $env:LOCALAPPDATA 'DeepSeekHarness'

# --- minimal .env loader (KEY=VALUE, # comments, optional quotes) -----------
$envFile = Join-Path $appDir '.env'
if (Test-Path $envFile) {
    Get-Content $envFile | ForEach-Object {
        $line = $_.Trim()
        if (-not $line -or $line.StartsWith('#')) { return }
        $idx = $line.IndexOf('=')
        if ($idx -lt 1) { return }
        $key = $line.Substring(0, $idx).Trim()
        $val = $line.Substring($idx + 1).Trim()
        if ($val.Length -ge 2) {
            $first = $val.Substring(0, 1); $last = $val.Substring($val.Length - 1, 1)
            if (($first -eq '"' -and $last -eq '"') -or ($first -eq "'" -and $last -eq "'")) {
                $val = $val.Substring(1, $val.Length - 2)
            }
        }
        # A real environment variable wins over the file.
        $existing = [Environment]::GetEnvironmentVariable($key)
        if (-not $existing) { [Environment]::SetEnvironmentVariable($key, $val) }
    }
}

# --- contract values, with the historical defaults --------------------------
$port = 3080
if ($env:DSH_PORT -match '^\d+$') { $port = [int]$env:DSH_PORT }
if ($env:DSH_BASE_URL -match '^[a-z]+://[^/]+:(\d+)') { $port = [int]$Matches[1] }

$trustedHost = $env:DSH_TAILNET_HOST
$workdir = $env:DSH_PROJECTS_DIR   # WSL path; empty = $HOME/projects inside WSL

$logDir = $appDir
if ($env:DSH_WSL_LOG_DIR -and (Test-Path $env:DSH_WSL_LOG_DIR)) { $logDir = $env:DSH_WSL_LOG_DIR }

$urlFile = Join-Path $appDir 'last-url.txt'

Add-Type -AssemblyName System.Windows.Forms

function Show-Error([string]$message) {
    [System.Windows.Forms.MessageBox]::Show($message, 'DeepSeek Harness', 'OK', 'Error') | Out-Null
}

if (-not $trustedHost -or $trustedHost -like 'YOUR-PC*') {
    Show-Error ("DSH_TAILNET_HOST is not set.`n`n" +
        "DSH web must be started with --trusted-host <host>.<tailnet>.ts.net, and the`n" +
        "printed URL uses that name. Set it in `%LOCALAPPDATA%\DeepSeekHarness\.env`n" +
        "(DSH_TAILNET_HOST=...) or as a Windows environment variable, then retry.`n`n" +
        "Find the name with:  tailscale status  (or ./setup.sh --dry-run in WSL)")
    exit 1
}

# --- Windows -> WSL path translation for the log file -----------------------
function Convert-ToWslPath([string]$path) {
    $full = [System.IO.Path]::GetFullPath($path)
    if ($full -match '^([A-Za-z]):\\(.*)$') {
        $drive = $Matches[1].ToLower()
        $rest = $Matches[2] -replace '\\', '/'
        return "/mnt/$drive/$rest"
    }
    return $null
}

function Test-Port {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $task = $client.ConnectAsync('127.0.0.1', $port)
        if ($task.Wait(300) -and $client.Connected) { return $true }
        return $false
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

function Get-UrlFromFile([string]$path) {
    if (Test-Path $path) {
        $match = Select-String -Path $path -Pattern "http://127\.0\.0\.1:$port/\?token=[A-Za-z0-9_\-]+" -AllMatches |
            Select-Object -Last 1
        if ($match) { return $match.Matches[0].Value }
    }
    return $null
}

function Get-SavedUrl {
    if (Test-Path $urlFile) {
        $value = (Get-Content $urlFile -Raw).Trim()
        if ($value) { return $value }
    }
    return $null
}

function Get-NewestLogUrl {
    $logs = Get-ChildItem -Path $logDir -Filter 'dsh-web-*.out.log' | Sort-Object LastWriteTime -Descending
    foreach ($log in $logs) {
        $value = Get-UrlFromFile $log.FullName
        if ($value) { return $value }
    }
    return $null
}

$mutex = New-Object System.Threading.Mutex($false, 'Local\DeepSeekHarnessLauncher')
$owned = $false
$url = $null
$outLog = $null

try {
    try {
        $owned = $mutex.WaitOne(0)
    } catch [System.Threading.AbandonedMutexException] {
        $owned = $true
    }

    New-Item -ItemType Directory -Force -Path $appDir | Out-Null
    New-Item -ItemType Directory -Force -Path $logDir | Out-Null

    if ($owned) {
        if (-not (Test-Port)) {
            $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
            $logName = "dsh-web-$stamp.out.log"
            $outLog = Join-Path $logDir $logName
            $wslLog = Convert-ToWslPath $outLog
            if (-not $wslLog) {
                Show-Error ("Cannot map the log directory to a WSL path:`n$logDir`n" +
                    "Set DSH_WSL_LOG_DIR to a location on a mounted drive.")
                exit 1
            }
            # The runtime is resolved inside WSL (PATH), so no absolute
            # /home/<user> path is baked into this script.
            $cdArg = ''
            if ($workdir) { $cdArg = "--cd '$workdir' " }
            $bashCommand = "exec `"`$(command -v dsh)`" web --no-open --trusted-host '$trustedHost' >> '$wslLog' 2>&1"
            $arguments = "$cdArg-- bash -lc `"$bashCommand`""

            Start-Process -FilePath "$env:SystemRoot\System32\wsl.exe" `
                -ArgumentList $arguments `
                -WindowStyle Hidden | Out-Null

            $deadline = (Get-Date).AddSeconds(90)
            while ((Get-Date) -lt $deadline) {
                Start-Sleep -Milliseconds 500
                $url = Get-UrlFromFile $outLog
                if ($url) { break }
                if ((Test-Path $outLog) -and (Select-String -Path $outLog -Pattern 'dsh: startup failed' -Quiet)) { break }
            }
        } else {
            $url = Get-SavedUrl
            if (-not $url) { $url = Get-NewestLogUrl }
        }
    } else {
        $deadline = (Get-Date).AddSeconds(90)
        while ((Get-Date) -lt $deadline) {
            if (Test-Port) {
                $url = Get-SavedUrl
                if (-not $url) { $url = Get-NewestLogUrl }
                break
            }
            Start-Sleep -Milliseconds 500
        }
    }

    if (-not $url) { $url = Get-SavedUrl }
    if (-not $url) { $url = Get-NewestLogUrl }
    if (-not $url -and (Test-Port)) { $url = "http://127.0.0.1:$port/" }

    if (-not $url) {
        $detail = ''
        if ($outLog -and (Test-Path $outLog)) {
            $detail = (Get-Content $outLog -Raw).Trim()
            if ($detail.Length -gt 1600) { $detail = $detail.Substring($detail.Length - 1600) }
        }
        Show-Error ("DeepSeek Harness did not start within 90 seconds.`n`nLog: $outLog`n`n$detail")
        exit 1
    }

    Set-Content -Path $urlFile -Value $url -NoNewline
    Start-Process $url
} catch {
    Show-Error ("DeepSeek Harness launcher failed.`n`n" + $_.Exception.Message)
    exit 1
} finally {
    if ($owned) {
        try { $mutex.ReleaseMutex() | Out-Null } catch { }
    }
    $mutex.Dispose()
}
