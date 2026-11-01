# Registers a Windows scheduled task for the watcher. Two ways to run it:
#
#   .\install_task.ps1 -AtLogon       (recommended) start "watch.py --loop" when you log on.
#                                     It keeps running and checks each item and shop on its
#                                     own "every", down to seconds (e.g. Takealot every 30s).
#   .\install_task.ps1 -Minutes 5     wake "watch.py" every N minutes for one pass (15 if left out).
#                                     Can't check anything more often than that.
#
# Both use the same task name, so running one replaces the other. The task runs with
# pythonw.exe, so no console window shows (output goes to watch.log; crash tracebacks to
# watch.out.log).
param([int]$Minutes = 15, [switch]$AtLogon, [string]$Name = "PokemonPriceWatcher")

$pythonw = Join-Path $PSScriptRoot ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $pythonw)) {
  $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
  if (-not $cmd) { throw "pythonw.exe not found: create .venv first (see README)." }
  $pythonw = $cmd.Source
}

if ($AtLogon) {
  $action = New-ScheduledTaskAction -Execute $pythonw -Argument "watch.py --loop" -WorkingDirectory $PSScriptRoot
  $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
  # No time limit; restart it if it ever dies.
  $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopIfGoingOnBatteries `
    -AllowStartIfOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
    -RestartCount 99 -RestartInterval (New-TimeSpan -Minutes 1)
  Register-ScheduledTask -TaskName $Name -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
  Start-ScheduledTask -TaskName $Name
  # A second task looks every 5 minutes and starts the watcher again if it died (killed, crashed).
  # It leaves a watcher stopped with stop_watcher.bat alone.
  $kaAction = New-ScheduledTaskAction -Execute $pythonw -Argument "watch.py --keepalive" -WorkingDirectory $PSScriptRoot
  $kaTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(5) -RepetitionInterval (New-TimeSpan -Minutes 5)
  Register-ScheduledTask -TaskName "$Name KeepAlive" -Action $kaAction -Trigger $kaTrigger -Settings $settings -Force | Out-Null
  Write-Host "Scheduled '$Name' to run the watcher continuously from logon, and started it now."
  Write-Host "'$Name KeepAlive' starts it again within 5 minutes if it ever dies."
  Write-Host "Stop it for now with stop_watcher.bat; it starts again at your next logon."
} else {
  $action = New-ScheduledTaskAction -Execute $pythonw -Argument "watch.py" -WorkingDirectory $PSScriptRoot
  $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $Minutes)
  $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopIfGoingOnBatteries `
    -AllowStartIfOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -MultipleInstances IgnoreNew
  Register-ScheduledTask -TaskName $Name -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
  Write-Host "Scheduled '$Name' to wake every $Minutes minute(s) with $pythonw (no window)."
}
Write-Host "Remove with: Unregister-ScheduledTask -TaskName $Name"
