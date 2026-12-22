# Stop the paper market and remove its auto-start task (scripts/install_autostart.ps1).
$name = "ASX Paper Market"
Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
Write-Output "Removed '$name'. Python processes it started stop with it; check Task Manager if the page still loads."
