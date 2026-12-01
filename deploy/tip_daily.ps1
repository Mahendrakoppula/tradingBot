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
    [string]$Out = "$HOME\.tipreader\tip_messages.jsonl"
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

Write-Log "=== daily run start ==="
try {
    & "$PSScriptRoot\tip_pull.ps1" -Limit $Limit -Out $Out 2>&1 | ForEach-Object { Write-Log $_ }
    if ($LASTEXITCODE -ne 0) { throw "pull failed with exit code $LASTEXITCODE" }

    $python = "$HOME\trading-bot\.venv\Scripts\python.exe"
    & $python "$PSScriptRoot\tip_sync.py" $Out 2>&1 | ForEach-Object { Write-Log $_ }
    if ($LASTEXITCODE -ne 0) { throw "sync failed with exit code $LASTEXITCODE" }

    Write-Log "=== daily run ok ==="
    exit 0
} catch {
    Write-Log "FAILED: $_"
    exit 1
}
