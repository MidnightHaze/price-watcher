# Registers a Windows scheduled task that wakes the watcher every N minutes.
# Each item and shop has its own "every" (and optional "only_between") in
# watchlist.yaml, so a wake-up only checks what is due and is otherwise silent.
# Run from this folder in PowerShell:  .\install_task.ps1               (every 15 minutes)
#                                      .\install_task.ps1 -Minutes 5
param([int]$Minutes = 15, [string]$Name = "PokemonPriceWatcher")

$bat = Join-Path $PSScriptRoot "run_watch.bat"
$action = New-ScheduledTaskAction -Execute $bat -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
  -RepetitionInterval (New-TimeSpan -Minutes $Minutes)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopIfGoingOnBatteries `
  -AllowStartIfOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $Name -Action $action -Trigger $trigger -Settings $settings -Force
Write-Host "Scheduled '$Name' to wake every $Minutes minute(s). Remove with: Unregister-ScheduledTask -TaskName $Name"
