# Keeps WSL (and so DevOps Agent) running on this PC, including after a reboot
# with nobody signed in. WSL shuts its Linux side down when nothing Windows-side is
# using it, which would stop the site; this registers a task that starts Ubuntu at
# boot and holds it open.
#
# Run once in PowerShell as Administrator:
#   powershell -ExecutionPolicy Bypass -File keep-wsl-running.ps1
# It asks for your Windows password so the task can run before you sign in.
# Remove it later with:  Unregister-ScheduledTask -TaskName "DevOps Agent WSL" -Confirm:$false

param([string]$Distro = "Ubuntu-22.04")

$installed = (wsl.exe --list --quiet) -replace "`0", "" | Where-Object { $_.Trim() -ne "" }
if ($installed -notcontains $Distro) {
    Write-Error "WSL distribution '$Distro' not found. Installed: $($installed -join ', ')"
    exit 1
}

$action    = New-ScheduledTaskAction -Execute "wsl.exe" -Argument "-d $Distro --exec /bin/sleep infinity"
$trigger   = New-ScheduledTaskTrigger -AtStartup
$settings  = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
               -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
               -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
$cred      = Get-Credential -UserName "$env:USERDOMAIN\$env:USERNAME" -Message "Your Windows password (stored by Task Scheduler so the task runs without sign-in)"

Register-ScheduledTask -TaskName "DevOps Agent WSL" -Action $action -Trigger $trigger -Settings $settings `
    -User $cred.UserName -Password $cred.GetNetworkCredential().Password -RunLevel Highest -Force | Out-Null
Start-ScheduledTask -TaskName "DevOps Agent WSL"

# The site is down whenever the PC sleeps or hibernates while plugged in.
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0

Write-Host "Registered 'DevOps Agent WSL' (runs at startup) and turned off sleep on AC power."
Write-Host "Check after your next restart, before signing in, that https://devopsagent.io still loads."
