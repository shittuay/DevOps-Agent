# Keeps WSL (and so DevOps Agent) running on this PC, including after a reboot
# with nobody signed in. WSL shuts its Linux side down when nothing Windows-side is
# using it, which would stop the site; this registers a task that starts Ubuntu at
# boot and holds it open.
#
# Run once in PowerShell as Administrator, from a Windows folder (not \\wsl.localhost):
#   powershell -ExecutionPolicy Bypass -File keep-wsl-running.ps1
# It asks for your Windows password (not your PIN) so the task can run before you sign in.
# With -AtLogOn it needs no password, but the site only starts once you sign in.
# Remove it later with:  Unregister-ScheduledTask -TaskName "DevOps Agent WSL" -Confirm:$false

param(
    [string]$Distro = "Ubuntu-22.04",
    [switch]$AtLogOn
)

$ErrorActionPreference = "Stop"
$TaskName = "DevOps Agent WSL"
$User = "$env:USERDOMAIN\$env:USERNAME"

$installed = (wsl.exe --list --quiet) -replace "`0", "" | Where-Object { $_.Trim() -ne "" }
if ($installed -notcontains $Distro) {
    Write-Error "WSL distribution '$Distro' not found. Installed: $($installed -join ', ')"
    exit 1
}

$action    = New-ScheduledTaskAction -Execute "wsl.exe" -Argument "-d $Distro --exec /bin/sleep infinity"
$settings  = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
               -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
               -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable

try {
    if ($AtLogOn) {
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User $User
        Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
            -User $User -RunLevel Highest -Force | Out-Null
        $when = "when you sign in"
    } else {
        $trigger = New-ScheduledTaskTrigger -AtStartup
        $cred = Get-Credential -UserName $User -Message "Your Windows account password, not your PIN (stored by Task Scheduler so the task runs without sign-in)"
        Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
            -User $cred.UserName -Password $cred.GetNetworkCredential().Password -RunLevel Highest -Force | Out-Null
        $when = "at startup"
    }
    Start-ScheduledTask -TaskName $TaskName
} catch {
    Write-Host ""
    Write-Host "The task was NOT registered: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host "If it says the password is incorrect, use your account password, not your PIN,"
    Write-Host "or re-run with -AtLogOn (no password; the site starts when you sign in)."
    exit 1
}

# The site is down whenever the PC sleeps or hibernates while plugged in.
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0

Write-Host "Registered '$TaskName' (runs $when) and turned off sleep on AC power."
if ($AtLogOn) {
    Write-Host "After a restart the site is down until you sign in."
} else {
    Write-Host "Check after your next restart, before signing in, that https://devopsagent.io still loads."
}
