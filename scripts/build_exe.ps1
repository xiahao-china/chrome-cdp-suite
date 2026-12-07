# Build single-file executable + AI usage doc bundle with PyInstaller
# Output folder (dist/chrome-cdp-tunnel/) contains strictly 2 files:
#   - chrome-cdp-tunnel.exe
#   - SKILL.md

param(
    [switch]$SkipTests,
    [string]$OutDir = "dist\chrome-cdp-tunnel"
)

$ErrorActionPreference = "Stop"
$env:UV_LINK_MODE = "copy"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    throw "Virtualenv not found at $py. Run uv sync --link-mode=copy --group dev --group build first."
}

if (-not $SkipTests) {
    Write-Host "[build] Running ruff and pytest preflight..."
    & $py -m ruff check .
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    & $py -m pytest -v
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$outFull = Join-Path $root $OutDir
$buildWork = Join-Path $root "build\pyinstaller"
$specDir = Join-Path $root "build"

New-Item -ItemType Directory -Path $outFull -Force | Out-Null
$targetExe = Join-Path $outFull "chrome-cdp-tunnel.exe"
if (Test-Path $targetExe) {
    try {
        Remove-Item -LiteralPath $targetExe -Force -ErrorAction Stop
    } catch {
        throw "Cannot overwrite $targetExe (likely locked by running 19100 suite). Run: `"$targetExe`" --stop --no-pause (keeps 19000 tunnel alive) and retry."
    }
}
if (Test-Path $specDir) {
    Remove-Item -Recurse -Force $specDir
}

$taobaoCliSrc = Join-Path $root "taobao_cli"
$assetsSrc = Join-Path $root "app\assets"

Write-Host "[build] Packaging single-file executable with PyInstaller..."
& $py -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --console `
    --name "chrome-cdp-tunnel" `
    --distpath $outFull `
    --workpath $buildWork `
    --specpath $specDir `
    --collect-all "patchright" `
    --collect-submodules "patchright" `
    --collect-submodules "uvicorn" `
    --collect-submodules "mcp.server" `
    --collect-submodules "mcp.shared" `
    --collect-submodules "mcp.types" `
    --collect-submodules "fastapi" `
    --collect-submodules "pydantic_settings" `
    --collect-submodules "httpx" `
    --collect-submodules "aiosqlite" `
    --collect-submodules "PIL" `
    --add-data "$taobaoCliSrc;taobao_cli" `
    --add-data "$assetsSrc;app\assets" `
    "run_launcher.py"

if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE"
}

Copy-Item -Path (Join-Path $root "skill\SKILL.md") -Destination (Join-Path $outFull "SKILL.md") -Force

# Clean temporary build artifacts
if (Test-Path $specDir) {
    Remove-Item -Recurse -Force $specDir
}

$files = Get-ChildItem -Path $outFull -File | Select-Object Name, Length
Write-Host "[build] Bundle ready at: $outFull"
$files | Format-Table -AutoSize
