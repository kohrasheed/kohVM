<#
.SYNOPSIS
  Register vmtool's watcher (and optionally the web UI) as Task Scheduler tasks that start
  when the sending user logs on.

.DESCRIPTION
  Classic Outlook can only be automated from the user's own interactive session, so the
  watcher must NOT run as a Windows service or "whether the user is logged on or not".
  These tasks start at logon of the current user, restart on failure, and never stop on
  idle or battery. Keep the PC from sleeping (power plan) and leave the user logged on
  (locked is fine).

  Run from an elevated or normal PowerShell as the sending user:
    .\deploy\windows\install-tasks.ps1 -InstallDir C:\vmtool -Config C:\vmtool\config.yaml -Web
  Remove with:
    .\deploy\windows\install-tasks.ps1 -Uninstall
#>
param(
    [string]$InstallDir = (Resolve-Path "$PSScriptRoot\..\..").Path,
    [string]$Config = "",
    [switch]$Web,
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
$names = @("vmtool-watch", "vmtool-web")

if ($Uninstall) {
    foreach ($n in $names) {
        if (Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $n -Confirm:$false
            Write-Host "removed $n"
        }
    }
    return
}

if (-not $Config) { $Config = Join-Path $InstallDir "config.yaml" }
$exe = Join-Path $InstallDir ".venv\Scripts\vmtool.exe"
if (-not (Test-Path $exe)) { throw "vmtool.exe not found at $exe (install the venv first, see README)" }
if (-not (Test-Path $Config)) { throw "config not found: $Config" }

$user = "$env:USERDOMAIN\$env:USERNAME"
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew

function Register-VmtoolTask([string]$name, [string]$arguments) {
    $action = New-ScheduledTaskAction -Execute $exe -Argument $arguments -WorkingDirectory $InstallDir
    Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Principal $principal `
        -Settings $settings -Description "vmtool ($arguments)" -Force | Out-Null
    Write-Host "registered $name -> $exe $arguments"
}

Register-VmtoolTask "vmtool-watch" "-c `"$Config`" watch"
if ($Web) { Register-VmtoolTask "vmtool-web" "-c `"$Config`" web" }

Write-Host "Start now with: Start-ScheduledTask -TaskName vmtool-watch"
Write-Host "Logs: <data_root>\logs\vmtool.log ; status: web UI > Settings > Scheduler"
