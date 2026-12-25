[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$ArchivePath
)

$ErrorActionPreference = "Stop"
$ArchivePath = (Resolve-Path -LiteralPath $ArchivePath).Path
$InstallRoot = Join-Path $env:LOCALAPPDATA "Programs\Skyfall"
$AppRoot = Join-Path $InstallRoot "app"
$UserDataRoot = Join-Path $env:LOCALAPPDATA "Skydive-Lite"
$StartMenu = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Skyfall"
$Marker = Join-Path $UserDataRoot "m29-installer-acceptance-marker.txt"
$ExtractRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("skyfall-installer-acceptance-" + [guid]::NewGuid().ToString("N"))
$InstallScript = Join-Path $ExtractRoot "installer\install.ps1"
$UninstallScript = Join-Path $AppRoot "installer\uninstall.ps1"
$HadInstall = Test-Path $InstallRoot
$HadUserData = Test-Path $UserDataRoot
$HadStartMenu = Test-Path $StartMenu

if ($HadInstall -or $HadUserData -or $HadStartMenu) {
    throw "Refusing destructive installer acceptance test: the runner already has Skyfall install or user-data paths."
}
if (-not (Test-Path -LiteralPath $ArchivePath -PathType Leaf)) {
    throw "Release archive does not exist: $ArchivePath"
}

try {
    Expand-Archive -LiteralPath $ArchivePath -DestinationPath $ExtractRoot -Force
    if (-not (Test-Path -LiteralPath $InstallScript -PathType Leaf)) {
        throw "Release archive does not contain installer/install.ps1."
    }

    Write-Host "Acceptance: clean per-user installation"
    & $InstallScript
    if (-not (Test-Path -LiteralPath (Join-Path $InstallRoot "Skyfall.ps1") -PathType Leaf)) {
        throw "The installed CLI launcher is missing."
    }
    if (-not (Test-Path -LiteralPath (Join-Path $InstallRoot "Skyfall-MCP.ps1") -PathType Leaf)) {
        throw "The installed MCP launcher is missing."
    }
    if (-not (Test-Path -LiteralPath $UninstallScript -PathType Leaf)) {
        throw "The installed uninstaller is missing."
    }
    if (-not (Test-Path -LiteralPath $StartMenu -PathType Container)) {
        throw "The per-user Start Menu shortcut directory is missing."
    }
    if (-not (Test-Path -LiteralPath (Join-Path $StartMenu "Skyfall.lnk") -PathType Leaf)) {
        throw "The per-user Start Menu shortcut was not created."
    }

    New-Item -ItemType Directory -Force -Path $UserDataRoot | Out-Null
    "preserve-this-user-data" | Set-Content -LiteralPath $Marker -Encoding UTF8

    Write-Host "Acceptance: failed upgrade restores the previous application"
    $PreviousAppFile = Join-Path $AppRoot "skyfall_v4.py"
    $PreviousAppHash = (Get-FileHash -LiteralPath $PreviousAppFile -Algorithm SHA256).Hash
    $PreviousAppMarker = Join-Path $AppRoot "m29-previous-install-marker.txt"
    "previous-install-must-be-restored" | Set-Content -LiteralPath $PreviousAppMarker -Encoding UTF8
    $LauncherPath = Join-Path $InstallRoot "Skyfall.ps1"
    $PreviousLauncherContent = Get-Content -LiteralPath $LauncherPath -Raw
    $PreviousMcpLauncherContent = Get-Content -LiteralPath (Join-Path $InstallRoot "Skyfall-MCP.ps1") -Raw
    $ExpectedUpgradeFailure = $false
    $FailureOutput = ""
    $env:SKYFALL_TEST_INSTALL_FAILURE = "after_app_and_launchers_updated"
    try {
        $FailureOutput = (& $InstallScript 2>&1 | Out-String)
    } catch {
        $FailureOutput += $_ | Out-String
        $ExpectedUpgradeFailure = $true
        Write-Host "Observed expected failure injected after app and launcher swap."
    } finally {
        Remove-Item Env:\SKYFALL_TEST_INSTALL_FAILURE -ErrorAction SilentlyContinue
    }
    if (-not $ExpectedUpgradeFailure) {
        throw "Failure injection did not stop the upgrade at the intended post-swap point."
    }
    if ($FailureOutput -notmatch "M29_TEST_FORCED_FAILURE_AFTER_APP_AND_LAUNCHERS_UPDATED") {
        throw "Failure injection did not occur after the app swap and launcher update stage."
    }
    $LauncherAfterFailure = Get-Content -LiteralPath $LauncherPath -Raw
    if ($LauncherAfterFailure.Trim() -ne $PreviousLauncherContent.Trim()) {
        throw "Failed upgrade did not restore the previous CLI launcher."
    }
    $RestoredMcpLauncher = Get-Content -LiteralPath (Join-Path $InstallRoot "Skyfall-MCP.ps1") -Raw
    if ($RestoredMcpLauncher.Trim() -ne $PreviousMcpLauncherContent.Trim()) {
        throw "Failed upgrade did not restore the previous MCP launcher."
    }
    $RestoredAppHash = (Get-FileHash -LiteralPath $PreviousAppFile -Algorithm SHA256).Hash
    if ($RestoredAppHash -ne $PreviousAppHash) {
        throw "Failed upgrade did not restore the previous application files."
    }
    if (-not (Test-Path -LiteralPath $PreviousAppMarker -PathType Leaf) -or
        (Get-Content -LiteralPath $PreviousAppMarker -Raw).Trim() -ne "previous-install-must-be-restored") {
        throw "Failed upgrade left the new application directory instead of restoring the previous install."
    }
    if (-not (Test-Path -LiteralPath $Marker -PathType Leaf)) {
        throw "Failed upgrade damaged existing user data."
    }
    if (Test-Path -LiteralPath $StartMenu) {
        Remove-Item -LiteralPath $StartMenu -Recurse -Force -ErrorAction Stop
    }

    Write-Host "Acceptance: in-place application upgrade preserves user data"
    & $InstallScript
    if (-not (Test-Path -LiteralPath $Marker -PathType Leaf)) {
        throw "The in-place upgrade did not preserve the user's data marker."
    }

    Write-Host "Acceptance: default uninstall removes app but preserves user data"
    & $UninstallScript -Confirm:$false
    if (Test-Path -LiteralPath $InstallRoot) {
        throw "Uninstaller left application files behind."
    }
    if (Test-Path -LiteralPath $StartMenu) {
        throw "Uninstaller left the Start Menu shortcut directory behind."
    }
    if (-not (Test-Path -LiteralPath $Marker -PathType Leaf)) {
        throw "Default uninstall deleted user data; this is a destructive regression."
    }

    Write-Host "M29 Windows install/upgrade/uninstall smoke test passed."
} finally {
    # This test refuses pre-existing user state, so it may clean only the paths it created.
    if (Test-Path -LiteralPath $InstallRoot) {
        if (Test-Path -LiteralPath $UninstallScript) {
            try { & $UninstallScript -Confirm:$false } catch { Write-Warning "Test cleanup uninstall reported: $($_.Exception.GetType().Name)" }
        }
        if (Test-Path -LiteralPath $InstallRoot) {
            Remove-Item -LiteralPath $InstallRoot -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    if (Test-Path -LiteralPath $StartMenu) {
        Remove-Item -LiteralPath $StartMenu -Recurse -Force -ErrorAction SilentlyContinue
    }
    if (-not $HadUserData -and (Test-Path -LiteralPath $UserDataRoot)) {
        Remove-Item -LiteralPath $UserDataRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
    if (Test-Path -LiteralPath $ExtractRoot) {
        Remove-Item -LiteralPath $ExtractRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}
