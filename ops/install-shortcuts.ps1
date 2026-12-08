$ErrorActionPreference = 'Stop'

$appDir = Join-Path $env:LOCALAPPDATA 'DeepSeekHarness'
$powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$icon = Join-Path $appDir 'dsh.ico'

function New-DshShortcut([string]$path, [string]$scriptName, [string]$description) {
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($path)
    $shortcut.TargetPath = $powershell
    $shortcut.Arguments = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + (Join-Path $appDir $scriptName) + '"'
    $shortcut.WorkingDirectory = $env:USERPROFILE
    $shortcut.IconLocation = "$icon,0"
    $shortcut.Description = $description
    $shortcut.WindowStyle = 7
    $shortcut.Save()
}

$desktop = [Environment]::GetFolderPath('Desktop')
New-DshShortcut (Join-Path $desktop 'DeepSeek Harness.lnk') 'launch.ps1' 'Open DeepSeek Harness in your browser'

$programs = Join-Path ([Environment]::GetFolderPath('Programs')) 'DeepSeek Harness'
New-Item -ItemType Directory -Force -Path $programs | Out-Null
New-DshShortcut (Join-Path $programs 'DeepSeek Harness.lnk') 'launch.ps1' 'Open DeepSeek Harness in your browser'
New-DshShortcut (Join-Path $programs 'Stop DeepSeek Harness.lnk') 'stop.ps1' 'Stop the DeepSeek Harness web server'

Write-Output 'Shortcuts created:'
Write-Output (Join-Path $desktop 'DeepSeek Harness.lnk')
Write-Output (Join-Path $programs 'DeepSeek Harness.lnk')
Write-Output (Join-Path $programs 'Stop DeepSeek Harness.lnk')
