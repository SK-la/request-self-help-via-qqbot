[CmdletBinding(SupportsShouldProcess = $true)]
param()

$ErrorActionPreference = "Stop"
$Root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot ".."))
$StartScript = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot "start-bridge.ps1"))
$Config = [IO.Path]::GetFullPath((Join-Path $Root "config.json"))
$TaskName = "QQCodexBridge"

function Test-CommandLineContains {
    param (
        [AllowNull()]
        [string]$CommandLine,

        [Parameter(Mandatory = $true)]
        [string]$Text
    )

    if ([string]::IsNullOrEmpty($CommandLine)) {
        return $false
    }

    return $CommandLine.IndexOf($Text, [StringComparison]::OrdinalIgnoreCase) -ge 0
}

function Get-BridgeProcesses {
    return @(Get-CimInstance -ClassName Win32_Process | Where-Object {
        $isLauncher = $_.Name -in @("powershell.exe", "pwsh.exe") -and
            (Test-CommandLineContains -CommandLine $_.CommandLine -Text $StartScript)
        $isBridgePython = $_.Name -in @("python.exe", "pythonw.exe") -and
            (Test-CommandLineContains -CommandLine $_.CommandLine -Text "-m qq_codex_bridge --config") -and
            (Test-CommandLineContains -CommandLine $_.CommandLine -Text $Config)

        $isLauncher -or $isBridgePython
    })
}

$taskStopped = $false
if (Get-Command -Name Get-ScheduledTask -ErrorAction SilentlyContinue) {
    $scheduledTasks = @(Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue)
    foreach ($scheduledTask in $scheduledTasks) {
        $taskTargetsBridge = @($scheduledTask.Actions | Where-Object {
            Test-CommandLineContains -CommandLine $_.Arguments -Text $StartScript
        }).Count -gt 0

        if ($taskTargetsBridge -and $scheduledTask.State -eq "Running" -and
            $PSCmdlet.ShouldProcess("Scheduled task '$($scheduledTask.TaskPath)$TaskName'", "Stop")) {
            Stop-ScheduledTask -TaskName $TaskName -TaskPath $scheduledTask.TaskPath -ErrorAction Stop
            $taskStopped = $true
            Start-Sleep -Milliseconds 500
        }
    }
}

$processes = @(Get-BridgeProcesses)
if ($processes.Count -eq 0 -and -not $taskStopped) {
    Write-Host "QQ Codex Bridge is not running."
    return
}

$processIds = [Collections.Generic.HashSet[uint32]]::new()
foreach ($process in $processes) {
    [void]$processIds.Add([uint32]$process.ProcessId)
}

$rootProcesses = @($processes | Where-Object {
    -not $processIds.Contains([uint32]$_.ParentProcessId)
})
$stoppedProcess = $false

foreach ($process in $rootProcesses) {
    $description = "QQ Codex Bridge process tree rooted at PID $($process.ProcessId)"
    if (-not $PSCmdlet.ShouldProcess($description, "Stop")) {
        continue
    }

    $taskkill = Join-Path $env:SystemRoot "System32\taskkill.exe"
    $output = & $taskkill /PID $process.ProcessId /T /F 2>&1
    if ($LASTEXITCODE -ne 0 -and (Get-Process -Id $process.ProcessId -ErrorAction SilentlyContinue)) {
        throw "Failed to stop $description. $($output -join ' ')"
    }

    $stoppedProcess = $true
    Write-Host "Stopped $description."
}

if ($stoppedProcess) {
    Start-Sleep -Milliseconds 500
    $remaining = @(Get-BridgeProcesses)
    if ($remaining.Count -gt 0) {
        $remainingIds = ($remaining | ForEach-Object { $_.ProcessId }) -join ", "
        throw "QQ Codex Bridge processes are still running: $remainingIds"
    }
}

if ($taskStopped -or $stoppedProcess) {
    Write-Host "QQ Codex Bridge stopped."
}
