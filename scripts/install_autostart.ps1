# Start the ASX 24/7 paper market (oracle + market + bots) by itself when you log in to
# Windows, with no console window. Free: Windows Task Scheduler. The launcher restarts a
# service that stops; a check every 5 minutes starts the launcher again if it is not running
# (a second copy is never started while one runs).
# Run:     powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1
# Remove:  powershell -ExecutionPolicy Bypass -File scripts\uninstall_autostart.ps1
# Log:     data\live\logs\launch.log    Trader page: http://127.0.0.1:8766/trade
$ErrorActionPreference = "Stop"
$name = "ASX Paper Market"
$root = Split-Path -Parent $PSScriptRoot
$pyw = Join-Path $root ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $pyw)) { throw "No $pyw - run 'uv sync' in $root first." }
$log = Join-Path $root "data\live\logs\launch.log"
$action = New-ScheduledTaskAction -Execute $pyw -Argument "-m engine.launch --log `"$log`"" -WorkingDirectory $root
$logon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$check = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$trigger = @($logon, $check)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
    -Description "ASX 24/7 paper market: python -m engine.launch (paper only)" -Force | Out-Null
Start-ScheduledTask -TaskName $name
Write-Output "Installed and started '$name'. Trader page: http://127.0.0.1:8766/trade  Log: $log"
