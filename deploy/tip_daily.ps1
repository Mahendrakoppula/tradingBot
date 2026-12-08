# Daily tip-channel monitor: pull here, load and score on the box.
#
# This is the whole daily job. Register it with -Install (once) and it runs
# itself on weekdays after the close; run it with no arguments to do one pass
# now.
#
#     .\deploy\tip_daily.ps1 -Install      # create the scheduled task
#     .\deploy\tip_daily.ps1               # run one pass now
#     .\deploy\tip_daily.ps1 -Uninstall    # remove the scheduled task
#
# It needs this machine awake: the Telegram session lives here on purpose, so
# the box never holds an account credential. A missed day is not lost data -
# the pull takes the last N messages and loading is idempotent, so the next
# run backfills whatever was skipped.
#
# Everything it does is read-and-measure. Nothing here places an order.
param(
    [switch]$Install,
    [switch]$Uninstall,
    [int]$Limit = 1500,
    [string]$Out = "$HOME\.tipreader\tip_messages.jsonl",
    [int]$Attempts = 5,
    [int]$NetworkWaitSeconds = 300
)

$ErrorActionPreference = "Stop"
$TaskName = "TipChannelDailyMonitor"
$repo     = Split-Path -Parent $PSScriptRoot
$log      = Join-Path $HOME ".tipreader\daily.log"

if ($Install) {
    # 16:05 IST: after the 15:30 close, so the session's own calls are resolved.
    $action = New-ScheduledTaskAction -Execute "powershell.exe" `
        -Argument ("-NoProfile -ExecutionPolicy Bypass -File `"$PSScriptRoot\tip_daily.ps1`"") `
        -WorkingDirectory $repo
    $trigger  = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday, Tuesday, Wednesday, Thursday, Friday -At 16:05
    # StartWhenAvailable catches up if the machine was asleep at 16:05.
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
        -DontStopIfGoingOnBatteries -AllowStartIfOnBatteries `
        -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
        -Settings $settings -Description "Pull the tip channel, load and score on the trading box." -Force | Out-Null
    Write-Output "registered scheduled task '$TaskName' - weekdays 16:05, catches up if the machine was off"
    Write-Output "log: $log"
    exit 0
}

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Output "removed scheduled task '$TaskName'"
    exit 0
}

function Write-Log([string]$msg) {
    $line = "{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
    Add-Content -Path $log -Value $line -Encoding utf8
    Write-Output $line
}

# MEASURED 2026-12-08. The 16:05 Friday run never fired (machine off), so
# StartWhenAvailable fired the catch-up at 09:59 on Monday - about twenty
# seconds after boot, before the network was up:
#
#   2026-12-08 09:59:39  === daily run start ===
#   2026-12-08 10:00:07  FAILED: Attempt 1 at connecting failed: TimeoutError:
#
# The same pull by hand at 10:31 worked first try. So the job did not fail
# because of Telegram or the session - it failed because it was the first
# thing to ask for the network on a cold boot, and then gave up for the day.
#
# Waiting for the network and retrying is safe to do blindly: the pull takes
# the last N messages (not a cursor), loading is ON CONFLICT DO NOTHING, and
# the paper book is keyed on (signal_id, exit_mode, stop_source). Running the
# whole thing twice produces the same rows, so a retry cannot double-count.
function Test-NetworkReady {
    try {
        return (Test-NetConnection -ComputerName "api.telegram.org" -Port 443 `
                    -WarningAction SilentlyContinue).TcpTestSucceeded
    } catch { return $false }
}

function Wait-ForNetwork([int]$seconds) {
    if (Test-NetworkReady) { return $true }
    Write-Log "network not ready - waiting up to ${seconds}s"
    $deadline = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Seconds 15
        if (Test-NetworkReady) {
            Write-Log "network up"
            return $true
        }
    }
    Write-Log "network still down after ${seconds}s - trying anyway"
    return $false
}

Write-Log "=== daily run start ==="
Wait-ForNetwork $NetworkWaitSeconds | Out-Null

$python = "$HOME\trading-bot\.venv\Scripts\python.exe"
# 30s, 60s, 120s, 240s - a cold boot settles inside this, and a genuinely
# broken session fails all five attempts in about eight minutes either way.
$backoff = 30
for ($i = 1; $i -le $Attempts; $i++) {
    try {
        & "$PSScriptRoot\tip_pull.ps1" -Limit $Limit -Out $Out 2>&1 | ForEach-Object { Write-Log $_ }
        if ($LASTEXITCODE -ne 0) { throw "pull failed with exit code $LASTEXITCODE" }

        & $python "$PSScriptRoot\tip_sync.py" $Out 2>&1 | ForEach-Object { Write-Log $_ }
        if ($LASTEXITCODE -ne 0) { throw "sync failed with exit code $LASTEXITCODE" }

        if ($i -gt 1) { Write-Log "recovered on attempt $i of $Attempts" }
        Write-Log "=== daily run ok ==="
        exit 0
    } catch {
        Write-Log "attempt $i of ${Attempts} failed: $_"
        if ($i -eq $Attempts) {
            Write-Log "FAILED: giving up after $Attempts attempts"
            exit 1
        }
        Write-Log "retrying in ${backoff}s"
        Start-Sleep -Seconds $backoff
        $backoff = $backoff * 2
    }
}
