[CmdletBinding(SupportsShouldProcess = $true, ConfirmImpact = "High")]
param([switch]$RemoveUserData)
$ErrorActionPreference = "Stop"
$InstallRoot = Join-Path $env:LOCALAPPDATA "Programs\Skyfall"
$UserDataRoot = Join-Path $env:LOCALAPPDATA "Skydive-Lite"
$StartMenu = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Skyfall"
$Running = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
    $_.Name -match '^python(w)?\.exe$' -and $_.CommandLine -match '(skyfall_v4\.py|orchestrator\.mcp_stdio|orchestrator\.central_host)'
}
if ($Running) { throw "Close Skyfall and its Host processes before uninstalling." }
if ($RemoveUserData) {
    $Confirmation = Read-Host "This permanently deletes databases, logs and workspaces. Type DELETE SKYFALL DATA"
    if ($Confirmation -cne "DELETE SKYFALL DATA") { throw "User data removal cancelled." }
}
if (Test-Path $InstallRoot) {
    $ResolvedInstall = (Resolve-Path $InstallRoot).Path
    $AllowedRoot = (Resolve-Path $env:LOCALAPPDATA).Path
    if (-not $ResolvedInstall.StartsWith($AllowedRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Install path escaped LocalAppData; refusing removal."
    }
    if ($PSCmdlet.ShouldProcess($ResolvedInstall, "Remove Skyfall application files and runtimes")) {
        Remove-Item -LiteralPath $InstallRoot -Recurse -Force
    }
}
if ((Test-Path $StartMenu) -and $PSCmdlet.ShouldProcess($StartMenu, "Remove Skyfall Start Menu shortcuts")) {
    Remove-Item -LiteralPath $StartMenu -Recurse -Force
}
if ($RemoveUserData -and (Test-Path $UserDataRoot)) {
    if ($PSCmdlet.ShouldProcess($UserDataRoot, "Permanently delete Skyfall user data")) {
        Remove-Item -LiteralPath $UserDataRoot -Recurse -Force
    }
} elseif (Test-Path $UserDataRoot) {
    Write-Host "User data was preserved at $UserDataRoot."
}
Write-Host "Skyfall application files were uninstalled."
