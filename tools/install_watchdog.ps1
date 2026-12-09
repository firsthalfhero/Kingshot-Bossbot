# Registers (or replaces) a Windows Task Scheduler task that runs watchdog.py every 5 minutes and at
# logon, so a dead supervisor is started again. Run once, from any folder:  powershell -File tools\install_watchdog.ps1
# Remove it with:  Unregister-ScheduledTask -TaskName 'Kingshot watchdog' -Confirm:$false
$root = Split-Path -Parent $PSScriptRoot
$py = Join-Path $root '.venv\Scripts\pythonw.exe'
$action = New-ScheduledTaskAction -Execute $py -Argument 'watchdog.py' -WorkingDirectory $root
$logon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$every = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
# Priority 4 = normal. The default, 7, is below-normal CPU with low I/O and memory priority, and the
# supervisor, bot and status page all inherit it: the page took 54-100 s per request (8-13 s at normal).
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -Priority 4 `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName 'Kingshot watchdog' -Action $action -Trigger @($logon, $every) `
    -Settings $settings -Description 'Starts the Kingshot supervisor if it is not running' -Force | Out-Null
Get-ScheduledTask -TaskName 'Kingshot watchdog' | Select-Object TaskName, State
