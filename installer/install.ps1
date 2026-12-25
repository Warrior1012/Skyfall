[CmdletBinding()]
param()
$ErrorActionPreference = "Stop"
$SourceRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$RequiredFiles = @("skyfall_v4.py", "requirements.txt", "orchestrator\app.py")
foreach ($File in $RequiredFiles) {
    if (-not (Test-Path (Join-Path $SourceRoot $File))) { throw "Installer source is incomplete; missing $File" }
}
$InstallRoot = Join-Path $env:LOCALAPPDATA "Programs\Skyfall"
$AppRoot = Join-Path $InstallRoot "app"
$Timestamp = Get-Date -Format "yyyyMMdd-HHmmss"
$StageApp = Join-Path $InstallRoot "app-staging-$Timestamp"
$BackupApp = Join-Path $InstallRoot "app-backup-$Timestamp"
$RuntimeRoot = Join-Path $InstallRoot "runtimes"
$RuntimePath = Join-Path $RuntimeRoot "py311-$Timestamp"
$StartMenu = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Skyfall"
$LauncherPath = Join-Path $InstallRoot "Skyfall.ps1"
$McpLauncherPath = Join-Path $InstallRoot "Skyfall-MCP.ps1"
$InstallationInfoPath = Join-Path $InstallRoot "INSTALLATION.txt"
$HadPreviousLauncher = $false
$HadPreviousMcpLauncher = $false
$HadPreviousInstallationInfo = $false
$PreviousLauncherContent = $null
$PreviousMcpLauncherContent = $null
$PreviousInstallationInfoContent = $null
$Running = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
    $_.Name -match '^python(w)?\.exe$' -and $_.CommandLine -match '(skyfall_v4\.py|orchestrator\.mcp_stdio|orchestrator\.central_host)'
}
if ($Running) { throw "Close Skyfall and its Host processes before installing or upgrading." }
New-Item -ItemType Directory -Force -Path $InstallRoot, $RuntimeRoot, $StageApp | Out-Null
try {
    & robocopy $SourceRoot $StageApp /MIR /R:2 /W:1 /XD ".git" ".venv" "venv" "tests" "__pycache__" ".pytest_cache" "dist" /XF "*.db" "*.sqlite" "*.sqlite3" "*.log" "*.tmp" ".env" ".env.*"
    if ($LASTEXITCODE -ge 8) { throw "Source staging failed (robocopy exit $LASTEXITCODE)." }
    if (-not (Get-Command py.exe -ErrorAction SilentlyContinue)) { throw "Python 3.11 is required. Install it from python.org and rerun." }
    & py -3.11 -c "import sys; raise SystemExit(0 if sys.version_info[:2] == (3, 11) else 1)"
    if ($LASTEXITCODE -ne 0) { throw "Python 3.11 could not be selected with py -3.11." }
    & py -3.11 -m venv $RuntimePath
    if ($LASTEXITCODE -ne 0) { throw "Could not create the isolated Skyfall runtime." }
    $RuntimePython = Join-Path $RuntimePath "Scripts\python.exe"
    $LockFile = Join-Path $StageApp "requirements-lock-win-py311.txt"
    if (Test-Path $LockFile) {
        $Requirements = $LockFile
    } else {
        $Requirements = Join-Path $StageApp "requirements.txt"
        Write-Warning "No release lock file found. Installing requirements.txt; use a versioned release archive for reproducible setup."
    }
    & $RuntimePython -m pip install -r $Requirements
    if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed." }
    & $RuntimePython -m pip check
    if ($LASTEXITCODE -ne 0) { throw "Dependency consistency failed; existing app remains unchanged." }
    $env:PYTHONPATH = $StageApp
    Push-Location $StageApp
    try {
        & $RuntimePython -m orchestrator.first_run --skip-ollama
        if ($LASTEXITCODE -ne 0) { throw "First-run checks failed; existing app remains unchanged." }
        & $RuntimePython -c "import skyfall_v4; from orchestrator.app import build_v4_session; from orchestrator.logging_setup import configure_logging"
        if ($LASTEXITCODE -ne 0) { throw "Runtime import smoke test failed; existing app remains unchanged." }
    } finally {
        Pop-Location
        Remove-Item Env:\PYTHONPATH -ErrorAction SilentlyContinue
    }
    $HadPreviousLauncher = Test-Path -LiteralPath $LauncherPath -PathType Leaf
    $HadPreviousMcpLauncher = Test-Path -LiteralPath $McpLauncherPath -PathType Leaf
    $HadPreviousInstallationInfo = Test-Path -LiteralPath $InstallationInfoPath -PathType Leaf
    $PreviousLauncherContent = if ($HadPreviousLauncher) { Get-Content -LiteralPath $LauncherPath -Raw } else { $null }
    $PreviousMcpLauncherContent = if ($HadPreviousMcpLauncher) { Get-Content -LiteralPath $McpLauncherPath -Raw } else { $null }
    $PreviousInstallationInfoContent = if ($HadPreviousInstallationInfo) { Get-Content -LiteralPath $InstallationInfoPath -Raw } else { $null }

    $HadPrevious = Test-Path $AppRoot
    if ($HadPrevious) { Move-Item -LiteralPath $AppRoot -Destination $BackupApp }
    try {
        Move-Item -LiteralPath $StageApp -Destination $AppRoot
        $Launcher = @'
$ErrorActionPreference = "Stop"
$InstallRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$AppRoot = Join-Path $InstallRoot "app"
$Runtime = Get-ChildItem (Join-Path $InstallRoot "runtimes") -Directory | Sort-Object LastWriteTime -Descending | Select-Object -First 1
if (-not $Runtime) { throw "Skyfall Python runtime is missing. Rerun the installer." }
$Python = Join-Path $Runtime.FullName "Scripts\python.exe"
Set-Location -LiteralPath $AppRoot
& $Python (Join-Path $AppRoot "skyfall_v4.py") @args
exit $LASTEXITCODE
'@
        $McpLauncher = @'
$ErrorActionPreference = "Stop"
$InstallRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$AppRoot = Join-Path $InstallRoot "app"
$Runtime = Get-ChildItem (Join-Path $InstallRoot "runtimes") -Directory | Sort-Object LastWriteTime -Descending | Select-Object -First 1
if (-not $Runtime) { throw "Skyfall Python runtime is missing. Rerun the installer." }
$Python = Join-Path $Runtime.FullName "Scripts\python.exe"
Set-Location -LiteralPath $AppRoot
& $Python -m orchestrator.mcp_gateway --transport stdio @args
exit $LASTEXITCODE
'@
        Set-Content -LiteralPath (Join-Path $InstallRoot "Skyfall.ps1") -Value $Launcher -Encoding UTF8
        Set-Content -LiteralPath (Join-Path $InstallRoot "Skyfall-MCP.ps1") -Value $McpLauncher -Encoding UTF8
        if ($env:SKYFALL_TEST_INSTALL_FAILURE -eq "after_app_and_launchers_updated") {
            throw "M29_TEST_FORCED_FAILURE_AFTER_APP_AND_LAUNCHERS_UPDATED"
        }
        New-Item -ItemType Directory -Force -Path $StartMenu | Out-Null
        $Shell = New-Object -ComObject WScript.Shell
        $Shortcut = $Shell.CreateShortcut((Join-Path $StartMenu "Skyfall.lnk"))
        $Shortcut.TargetPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
        $Shortcut.Arguments = '-NoProfile -ExecutionPolicy Bypass -File "' + (Join-Path $InstallRoot "Skyfall.ps1") + '"'
        $Shortcut.WorkingDirectory = $InstallRoot
        $Shortcut.Save()
        @"
Skyfall was installed for the current Windows user.
Launch: $InstallRoot\Skyfall.ps1
MCP stdio: $InstallRoot\Skyfall-MCP.ps1
User data, databases and logs remain in %LOCALAPPDATA%\Skydive-Lite.
This installer does not install Ollama or download any model.
"@ | Set-Content -LiteralPath (Join-Path $InstallRoot "INSTALLATION.txt") -Encoding UTF8
    } catch {
        if (Test-Path $AppRoot) { Remove-Item -LiteralPath $AppRoot -Recurse -Force }
        if ($HadPrevious -and (Test-Path $BackupApp)) { Move-Item -LiteralPath $BackupApp -Destination $AppRoot }
        throw
    }
    Get-ChildItem -LiteralPath $InstallRoot -Directory -Filter "app-backup-*" |
        Sort-Object LastWriteTime -Descending | Select-Object -Skip 2 |
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
    Get-ChildItem -LiteralPath $RuntimeRoot -Directory -Filter "py311-*" |
        Sort-Object LastWriteTime -Descending | Select-Object -Skip 2 |
        Where-Object { $_.FullName -ne $RuntimePath } |
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
    Write-Host "Skyfall installed. User data was preserved at $env:LOCALAPPDATA\Skydive-Lite."
} catch {
    if (Test-Path $StageApp) { Remove-Item -LiteralPath $StageApp -Recurse -Force -ErrorAction SilentlyContinue }
    if (Test-Path $RuntimePath) { Remove-Item -LiteralPath $RuntimePath -Recurse -Force -ErrorAction SilentlyContinue }

    # Restore all app launch metadata as well as the app directory. Otherwise a
    # failed upgrade could leave launchers pointing at the deleted new runtime.
    try {
        if ($HadPreviousLauncher) {
            Set-Content -LiteralPath $LauncherPath -Value $PreviousLauncherContent -Encoding UTF8
        } else {
            Remove-Item -LiteralPath $LauncherPath -Force -ErrorAction SilentlyContinue
        }
        if ($HadPreviousMcpLauncher) {
            Set-Content -LiteralPath $McpLauncherPath -Value $PreviousMcpLauncherContent -Encoding UTF8
        } else {
            Remove-Item -LiteralPath $McpLauncherPath -Force -ErrorAction SilentlyContinue
        }
        if ($HadPreviousInstallationInfo) {
            Set-Content -LiteralPath $InstallationInfoPath -Value $PreviousInstallationInfoContent -Encoding UTF8
        } else {
            Remove-Item -LiteralPath $InstallationInfoPath -Force -ErrorAction SilentlyContinue
        }
    } catch {
        throw "Installer failed and previous launch metadata could not be restored. Review $InstallRoot before launching Skyfall."
    }
    throw
}
