# Registers a Windows scheduled task that wakes the watcher every N minutes.
# Each item and shop has its own "every" (and optional "only_between") in
# watchlist.yaml, so a wake-up only checks what is due and is otherwise silent.
# The task runs watch.py with pythonw.exe, so no console window flashes up
# (output goes to watch.log; crash tracebacks to watch.out.log).
# Run from this folder in PowerShell:  .\install_task.ps1               (every 15 minutes)
#                                      .\install_task.ps1 -Minutes 5
param([int]$Minutes = 15, [string]$Name = "PokemonPriceWatcher")

$pythonw = Join-Path $PSScriptRoot ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $pythonw)) {
  $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
  if (-not $cmd) { throw "pythonw.exe not found: create .venv first (see README)." }
  $pythonw = $cmd.Source
}
$action = New-ScheduledTaskAction -Execute $pythonw -Argument "watch.py" -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
  -RepetitionInterval (New-TimeSpan -Minutes $Minutes)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopIfGoingOnBatteries `
  -AllowStartIfOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $Name -Action $action -Trigger $trigger -Settings $settings -Force
Write-Host "Scheduled '$Name' to wake every $Minutes minute(s) with $pythonw (no window)."
Write-Host "Remove with: Unregister-ScheduledTask -TaskName $Name"
