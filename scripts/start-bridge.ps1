# Start the bridge from this repository. Secrets come from the user environment.
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$Python = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) {
    py -3 -m venv (Join-Path $Root ".venv")
    & $Python -m pip install --upgrade pip
    & $Python -m pip install -e $Root
}

$Config = Join-Path $Root "config.json"
if (-not (Test-Path $Config)) {
    Write-Error "Copy config.example.json to config.json and replace the placeholders. Do not put the QQ secret or the Codex API key in that file."
}

$ConfigValues = Get-Content -LiteralPath $Config -Raw | ConvertFrom-Json
$EnvironmentVariableNames = @(
    $ConfigValues.qq.secret_env
    $ConfigValues.codex.api_key_env
) | Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) } | Select-Object -Unique

foreach ($EnvironmentVariableName in $EnvironmentVariableNames) {
    if ([string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable($EnvironmentVariableName, "Process"))) {
        $UserValue = [Environment]::GetEnvironmentVariable($EnvironmentVariableName, "User")
        if (-not [string]::IsNullOrWhiteSpace($UserValue)) {
            [Environment]::SetEnvironmentVariable($EnvironmentVariableName, $UserValue, "Process")
        }
    }
}

& $Python -m qq_codex_bridge --config $Config
exit $LASTEXITCODE
