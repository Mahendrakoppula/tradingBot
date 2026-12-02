<#
.SYNOPSIS
    Poll the tip channel during market hours and book each call as it arrives.

.DESCRIPTION
    The daily job at 16:05 replays the whole day at once. This does the same
    work on a loop while the market is open, so the book fills in as calls
    land instead of after the close.

    WHAT THIS ACTUALLY BUYS YOU, stated plainly so it is not oversold:

      * The P&L will be very close to the 16:05 replay, because both price
        the same journaled chain. Polling faster cannot invent quotes that
        were never recorded. With TECH_CHAIN_JOURNAL_SECONDS=60 the grid is
        a minute wide instead of five, and that is where any difference
        between live and replay comes from - not from the polling.
      * What is genuinely new is `seen_at`: the moment WE first saw each
        message, against the time the channel stamped on it. A call that is
        edited or backdated reads as clean and early in every replay. The
        first sighting is the only thing that can contradict it, and it only
        exists if something was watching at the time.

    TRUST BOUNDARY, unchanged. The Telegram session is full account access
    and never leaves this machine. This script pulls locally, then hands the
    messages to the box, which holds the database and the chain. Nothing here
    needs database credentials and nothing there needs the session.

    NOT A TRADING PATH. No order is placed anywhere. The box writes paper
    rows to tip_paper_trades, which no part of the engine reads.

.EXAMPLE
    .\deploy\tip_live.ps1                 # poll every 5 min, 09:10-15:35 IST
    .\deploy\tip_live.ps1 -EveryMinutes 2
    .\deploy\tip_live.ps1 -Install        # run it automatically on weekdays
    .\deploy\tip_live.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [int]$EveryMinutes = 5,
    [int]$Limit = 300,
    [string]$Out = "$HOME\.tipreader\tip_messages_live.jsonl",
    [switch]$Install,
    [switch]$Uninstall,
    [switch]$Once
)

$ErrorActionPreference = "Stop"
$TaskName = "TipChannelLiveMonitor"
$LogFile = "$HOME\.tipreader\live.log"

function Write-Log {
    param([Parameter(ValueFromPipeline = $true)]$Message)
    process {
        $line = "{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Message
        Write-Host $line
        Add-Content -Path $LogFile -Value $line -Encoding utf8
    }
}

if ($Install) {
    # StartWhenAvailable so a laptop that was asleep at 09:10 still catches up
    # rather than silently skipping the whole session.
    $action = New-ScheduledTaskAction -Execute "powershell.exe" `
        -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -EveryMinutes $EveryMinutes"
    $trigger = New-ScheduledTaskTrigger -Weekly `
        -DaysOfWeek Monday, Tuesday, Wednesday, Thursday, Friday -At 09:10
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
        -ExecutionTimeLimit (New-TimeSpan -Hours 7)
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
        -Settings $settings -Description "Poll the tip channel and paper-book each call as it arrives" -Force | Out-Null
    Write-Host "Installed '$TaskName': weekdays 09:10, polling every $EveryMinutes min until 15:35."
    Write-Host "Log: $LogFile"
    return
}

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Removed '$TaskName'."
    return
}

$python = "$HOME\trading-bot\.venv\Scripts\python.exe"
if (-not (Test-Path $python)) { throw "python not found at $python" }

# IST, regardless of what this machine's clock is set to.
function Get-IstNow {
    [System.TimeZoneInfo]::ConvertTimeBySystemTimeZoneId(
        [DateTime]::UtcNow, "India Standard Time")
}

function Invoke-Poll {
    & "$PSScriptRoot\tip_pull.ps1" -Limit $Limit -Out $Out 2>&1 | Write-Log
    if ($LASTEXITCODE -ne 0) { Write-Log "pull failed - skipping this cycle"; return }
    & $python "$PSScriptRoot\tip_sync.py" $Out 2>&1 | Write-Log
}

Write-Log "=== live monitor start (every $EveryMinutes min) ==="
if ($Once) { Invoke-Poll; Write-Log "=== single poll done ==="; return }

$sessionEnd = [TimeSpan]::new(15, 35, 0)
while ((Get-IstNow).TimeOfDay -lt $sessionEnd) {
    try { Invoke-Poll }
    catch {
        # One bad cycle - a dropped connection, a 429 - must not end the day.
        Write-Log "cycle failed: $($_.Exception.Message)"
    }
    $next = (Get-IstNow).AddMinutes($EveryMinutes)
    if ($next.TimeOfDay -ge $sessionEnd) { break }
    Start-Sleep -Seconds ($EveryMinutes * 60)
}
Write-Log "=== live monitor done (session over) ==="
