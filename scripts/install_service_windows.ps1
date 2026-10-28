# Installs the agent as a Windows scheduled task that starts at boot (no login needed)
# and restarts on failure. Run from an elevated (Administrator) PowerShell:
#
#   powershell -ExecutionPolicy Bypass -File scripts\install_service_windows.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\install_service_windows.ps1 -Uninstall
#
# Start/stop by hand:  Start-ScheduledTask PersonalAgent  /  Stop-ScheduledTask PersonalAgent

param([switch]$Uninstall)

$TaskName = "PersonalAgent"
$Root = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Root ".venv\Scripts\python.exe"
$Runner = Join-Path $Root "scripts\run_service.py"
$LogDir = Join-Path $Root "data\logs"

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed scheduled task $TaskName."
    exit 0
}

if (-not (Test-Path $Python)) { throw "Virtualenv not found at $Python. Create it first (see README)." }
New-Item -ItemType Directory -Force $LogDir | Out-Null

# cmd /c lets us redirect the runner's output to a log file.
$Action = New-ScheduledTaskAction -Execute "cmd.exe" `
    -Argument "/c `"`"$Python`" `"$Runner`" >> `"$LogDir\service.log`" 2>&1`"" `
    -WorkingDirectory $Root
$Trigger = New-ScheduledTaskTrigger -AtStartup
$Trigger.Delay = "PT30S"   # give the network a moment after boot
# S4U = run whether or not you're logged in, without storing your password.
$Principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType S4U -RunLevel Limited
$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Principal $Principal `
    -Settings $Settings -Description "Personal WhatsApp AI agent" -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName

Write-Host "Installed and started '$TaskName'. It starts at boot and restarts if it crashes."
Write-Host "Logs: $LogDir"
Write-Host ""
Write-Host "Keep the PC awake while plugged in (recommended):"
Write-Host "  powercfg /change standby-timeout-ac 0"
Write-Host "  powercfg /change hibernate-timeout-ac 0"
Write-Host "Note: a visible browser (BROWSER_HEADLESS=false) needs a logged-in desktop; use headless for the service."
