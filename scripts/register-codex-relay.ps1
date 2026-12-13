$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Root ".venv\Scripts\python.exe"
$Config = Join-Path $Root "config.json"

if (-not (Test-Path -LiteralPath $Config)) {
    throw "Copy config.example.json to config.json before registering the Codex relay."
}

if (-not (Test-Path -LiteralPath $Python)) {
    py -3 -m venv (Join-Path $Root ".venv")
    if ($LASTEXITCODE -ne 0) { throw "Could not create the bridge Python environment." }
}

& $Python -m pip install -e $Root
if ($LASTEXITCODE -ne 0) { throw "Could not install the bridge and MCP dependencies." }

$Codex = Get-Command codex -ErrorAction SilentlyContinue
if (-not $Codex) { throw "codex was not found on PATH." }

$Servers = (& $Codex.Source mcp list 2>&1 | Out-String)
if ($Servers -match "(?m)^qqbot_relay\s") {
    throw "qqbot_relay is already registered. Remove or update that entry before running this installer again."
}

& $Codex.Source mcp add qqbot_relay -- $Python -m qq_codex_bridge.relay_mcp --config $Config
if ($LASTEXITCODE -ne 0) { throw "Could not register qqbot_relay with Codex." }

Write-Output "Codex Desktop relay registered. Restart Codex Desktop to load it."
