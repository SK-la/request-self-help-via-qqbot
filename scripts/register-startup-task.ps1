# Register a per-user logon task. Run this in the Windows account that holds the
# QQ secret and the Codex API key. The task does not embed those values.
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Start = Join-Path $PSScriptRoot "start-bridge.ps1"

$Action = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$Start`"" `
    -WorkingDirectory $Root
$Trigger = New-ScheduledTaskTrigger -AtLogOn
$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero)

Register-ScheduledTask `
    -TaskName "QQCodexBridge" `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Description "Forward QQ group tickets to local Codex" `
    -Force | Out-Null

Write-Host "Registered QQCodexBridge for the current user. It starts at logon. Stay signed in so the WebSocket and Codex can run."
Write-Host "Remove it with: Unregister-ScheduledTask -TaskName QQCodexBridge -Confirm:`$false"
