# Registers a Windows scheduled task that runs the watcher every N hours.
# Run from this folder in PowerShell:  .\install_task.ps1            (every 2 hours)
#                                      .\install_task.ps1 -Hours 1
param([int]$Hours = 2, [string]$Name = "PokemonPriceWatcher")

$bat = Join-Path $PSScriptRoot "run_watch.bat"
$action = New-ScheduledTaskAction -Execute $bat -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
  -RepetitionInterval (New-TimeSpan -Hours $Hours)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopIfGoingOnBatteries `
  -AllowStartIfOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 30)

Register-ScheduledTask -TaskName $Name -Action $action -Trigger $trigger -Settings $settings -Force
Write-Host "Scheduled '$Name' every $Hours hour(s). Remove with: Unregister-ScheduledTask -TaskName $Name"
