[CmdletBinding()]
param([string]$OutputDirectory = "")
$ErrorActionPreference = "Stop"
$SourceRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if ([string]::IsNullOrWhiteSpace($OutputDirectory)) { $OutputDirectory = Join-Path $SourceRoot "dist" }
New-Item -ItemType Directory -Force -Path $OutputDirectory | Out-Null
$Stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$WorkRoot = Join-Path ([System.IO.Path]::GetTempPath()) "skyfall-release-$Stamp"
$Runtime = Join-Path $WorkRoot "runtime"
$Package = Join-Path $WorkRoot "package"
$Python = Join-Path $Runtime "Scripts\python.exe"
$Archive = Join-Path $OutputDirectory "Skyfall-V4-Windows-Python311-$Stamp.zip"
try {
    New-Item -ItemType Directory -Force -Path $Package | Out-Null
    if (-not (Get-Command py.exe -ErrorAction SilentlyContinue)) { throw "Python 3.11 launcher is required." }
    & py -3.11 -m venv $Runtime
    if ($LASTEXITCODE -ne 0) { throw "Python 3.11 is required to build the release archive." }
    & $Python -m pip install -r (Join-Path $SourceRoot "requirements.txt")
    if ($LASTEXITCODE -ne 0) { throw "Could not resolve core runtime dependencies." }
    & $Python -m pip check
    if ($LASTEXITCODE -ne 0) { throw "Dependency consistency check failed." }
    $Lock = Join-Path $WorkRoot "requirements-lock-win-py311.txt"
    & $Python -m pip freeze | Set-Content -LiteralPath $Lock -Encoding ASCII
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $Lock)) { throw "Could not generate the Windows/Python 3.11 dependency lock." }
    $Inventory = Join-Path $WorkRoot "THIRD_PARTY_NOTICES.md"
    & $Python (Join-Path $SourceRoot "release_tools\generate_dependency_inventory.py") --output $Inventory
    if ($LASTEXITCODE -ne 0) { throw "Dependency/license inventory generation failed." }
    & robocopy $SourceRoot $Package /MIR /R:2 /W:1 /XD ".git" ".venv" "venv" "tests" "__pycache__" ".pytest_cache" "dist" /XF "*.db" "*.sqlite" "*.sqlite3" "*.log" "*.tmp" ".env" ".env.*"
    if ($LASTEXITCODE -ge 8) { throw "Source archive staging failed (robocopy exit $LASTEXITCODE)." }
    Copy-Item -LiteralPath $Lock -Destination (Join-Path $Package "requirements-lock-win-py311.txt") -Force
    Copy-Item -LiteralPath $Inventory -Destination (Join-Path $Package "THIRD_PARTY_NOTICES.md") -Force
    if (Test-Path $Archive) { Remove-Item -LiteralPath $Archive -Force }
    Compress-Archive -Path (Join-Path $Package "*") -DestinationPath $Archive -CompressionLevel Optimal
    Write-Host "Release archive created: $Archive"
    Write-Host "Lock contains pinned installed versions for Windows/Python 3.11."
    Write-Host "License metadata is an inventory only; entries marked UNKNOWN require upstream review."
    Write-Host "Extract the archive and run installer\install.ps1."
    # robocopy uses 1 for successful file copies; do not leak that native status as the script exit code.
    $global:LASTEXITCODE = 0
} finally {
    if (Test-Path $WorkRoot) { Remove-Item -LiteralPath $WorkRoot -Recurse -Force -ErrorAction SilentlyContinue }
}
