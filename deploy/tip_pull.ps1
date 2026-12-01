# Pull the tip channel's raw messages on THIS machine.
#
# This is the only step that touches the Telegram session, and it is
# deliberately the only step that runs here: it needs no database, no AWS
# credentials and no network access to the server. It writes a file.
#
# Config lives OUTSIDE the repo, in $HOME\.tipreader\env, because the repo is
# pushed to GitHub and the session file is full access to your Telegram
# account. Expected keys (one per line, KEY=VALUE, no quotes):
#
#     TIP_TG_API_ID=...
#     TIP_TG_API_HASH=...
#     TIP_TG_CHANNELS=exact_channel_handle
#
# First run only:
#     .\deploy\tip_pull.ps1 -Login
#
# To find a private channel's numeric id (it has no @handle), once:
#     .\deploy\tip_pull.ps1 -Channels
#
# Then, any time:
#     .\deploy\tip_pull.ps1
#
param(
    [switch]$Login,
    [switch]$Channels,
    [int]$Limit = 500,
    [string]$Out = "$HOME\.tipreader\tip_messages.jsonl"
)

$ErrorActionPreference = "Stop"

$cfgDir  = Join-Path $HOME ".tipreader"
$cfgFile = Join-Path $cfgDir "env"
$python  = "$HOME\trading-bot\.venv\Scripts\python.exe"

if (-not (Test-Path $cfgFile)) {
    Write-Error "missing $cfgFile - see the comment at the top of this script"
}
if (-not (Test-Path $python)) {
    Write-Error "missing $python"
}

# Load KEY=VALUE pairs into the process environment only. Nothing is echoed:
# TIP_TG_API_HASH must not end up in a console scrollback or a transcript.
foreach ($line in Get-Content $cfgFile) {
    $t = $line.Trim()
    if ($t -eq "" -or $t.StartsWith("#")) { continue }
    $i = $t.IndexOf("=")
    if ($i -lt 1) { continue }
    $name  = $t.Substring(0, $i).Trim()
    $value = $t.Substring($i + 1).Trim()
    Set-Item -Path "env:$name" -Value $value
}

# Keep the session beside the config, not in the repo or the working directory.
$env:TIP_TG_SESSION = Join-Path $cfgDir "tipreader.session"

# Only a pull reads messages, so only a pull needs the read guard.
# -Login and -Channels both run BEFORE the channel id can be known:
# -Login is how you authenticate at all, -Channels is how you learn the id.
$need = @("TIP_TG_API_ID", "TIP_TG_API_HASH")
if (-not ($Login -or $Channels)) { $need += "TIP_TG_CHANNELS" }
foreach ($required in $need) {
    if (-not (Get-Item "env:$required" -ErrorAction SilentlyContinue)) {
        Write-Error "$required is not set in $cfgFile"
    }
}

Push-Location $PSScriptRoot\..
try {
    if ($Login) {
        & $python -m trading_bot.external_cli login
    } elseif ($Channels) {
        & $python -m trading_bot.external_cli channels
    } else {
        & $python -m trading_bot.external_cli pull --limit $Limit --out $Out
        if ($LASTEXITCODE -eq 0) {
            Write-Output ""
            Write-Output "Pulled to: $Out"
            Write-Output "That file is a verbatim copy of a private channel - it is gitignored."
        }
    }
} finally {
    Pop-Location
}
exit $LASTEXITCODE
