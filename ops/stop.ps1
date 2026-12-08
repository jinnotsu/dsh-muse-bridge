# stop.ps1 — stop the DSH web server running inside WSL.
#
# The WSL distribution is not hardcoded: wsl.exe without -d targets the default
# distribution. The token-URL carrier file lives in this script's directory
# (%LOCALAPPDATA%\DeepSeekHarness), same as launch.ps1.

$ErrorActionPreference = 'SilentlyContinue'

$appDir = Join-Path $env:LOCALAPPDATA 'DeepSeekHarness'
$urlFile = Join-Path $appDir 'last-url.txt'

Add-Type -AssemblyName System.Windows.Forms

$answer = [System.Windows.Forms.MessageBox]::Show(
    'Stop the DeepSeek Harness web server?',
    'DeepSeek Harness',
    'YesNo',
    'Question')

if ($answer -ne 'Yes') { exit 0 }

& "$env:SystemRoot\System32\wsl.exe" -- bash -lc "pkill -f 'dsh-node/bin/ds[h] web' || pkill -f '@deepseek-ai/dsh/lib/bin[.]js web' || true"
Start-Sleep -Milliseconds 700
Remove-Item $urlFile -Force

[System.Windows.Forms.MessageBox]::Show(
    'DeepSeek Harness has been stopped.',
    'DeepSeek Harness',
    'OK',
    'Information') | Out-Null
