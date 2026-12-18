[CmdletBinding()]
param(
    [string]$AppTargets = "notepad.exe,calc.exe"
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$fixtureDirectory = Join-Path $PSScriptRoot "fixtures"
$fixtureUrl = "http://127.0.0.1:8765/unfamiliar_registration.html"
$browserTarget = "Skyfall Local Registration Test"
$serverProcess = $null
$integrationExitCode = 1

function Assert-LastExitCode([string]$Step) {
    if ($LASTEXITCODE -ne 0) {
        throw "$Step failed with exit code $LASTEXITCODE."
    }
}

try {
    if ($env:OS -ne "Windows_NT") {
        throw "The V2 real-desktop acceptance suite must run on Windows 10/11."
    }

    Set-Location $repoRoot

    if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
        throw "Python was not found on PATH. Activate Skyfall's virtual environment first."
    }

    if (-not (Test-Path (Join-Path $fixtureDirectory "unfamiliar_registration.html"))) {
        throw "The local V2 registration fixture is missing."
    }

    if (Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue) {
        throw "Port 8765 is already in use. Stop the existing server before running this script."
    }

    Write-Host "Starting the local-only V2 fixture server..."
    $pythonPath = (Get-Command python).Source
    $serverProcess = Start-Process -FilePath $pythonPath -ArgumentList @(
        "-m", "http.server", "8765", "--bind", "127.0.0.1", "--directory", $fixtureDirectory
    ) -WorkingDirectory $repoRoot -WindowStyle Hidden -PassThru

    $serverReady = $false
    for ($attempt = 0; $attempt -lt 30; $attempt++) {
        $client = New-Object System.Net.Sockets.TcpClient
        try {
            $client.Connect("127.0.0.1", 8765)
            $serverReady = $true
            break
        }
        catch {
            Start-Sleep -Milliseconds 300
        }
        finally {
            $client.Dispose()
        }
    }
    if (-not $serverReady) {
        throw "The local fixture server did not start on 127.0.0.1:8765."
    }

    Write-Host "Opening the harmless local registration fixture in your default browser..."
    Start-Process $fixtureUrl
    Write-Host ""
    Write-Host "Keep the fixture tab open. Its page title is '$browserTarget'."
    Write-Host "Keep these application targets open: $AppTargets"
    [void](Read-Host "After the fixture page has loaded, press Enter to run all acceptance tests")

    Write-Host ""
    Write-Host "Checking installed Python dependencies..."
    python -m pip check
    Assert-LastExitCode "pip check"

    Write-Host ""
    Write-Host "Running all offline unit and regression tests..."
    python -m pytest -q
    Assert-LastExitCode "Unit/regression test suite"

    $oldRun = $env:SKYFALL_RUN_WINDOWS_INTEGRATION
    $oldTargets = $env:SKYFALL_TEST_APP_TARGETS
    $oldBrowser = $env:SKYFALL_TEST_BROWSER_TARGET

    try {
        $env:SKYFALL_RUN_WINDOWS_INTEGRATION = "1"
        $env:SKYFALL_TEST_APP_TARGETS = $AppTargets
        $env:SKYFALL_TEST_BROWSER_TARGET = $browserTarget

        Write-Host ""
        Write-Host "Running real Windows app, capture, OCR, visual, and browser Observe-Act-Verify acceptance..."
        python -m pytest -v -m windows_integration tests/windows_integration
        $integrationExitCode = $LASTEXITCODE
        if ($integrationExitCode -ne 0) {
            throw "Real Windows integration suite failed with exit code $integrationExitCode."
        }
    }
    finally {
        $env:SKYFALL_RUN_WINDOWS_INTEGRATION = $oldRun
        $env:SKYFALL_TEST_APP_TARGETS = $oldTargets
        $env:SKYFALL_TEST_BROWSER_TARGET = $oldBrowser
    }

    Write-Host ""
    Write-Host "V2 acceptance suites passed. Review any skipped tests shown above."
}
catch {
    Write-Error $_
    exit 1
}
finally {
    if ($serverProcess -and -not $serverProcess.HasExited) {
        Stop-Process -Id $serverProcess.Id -Force -ErrorAction SilentlyContinue
    }
}

if ($integrationExitCode -eq 0) {
    exit 0
}
