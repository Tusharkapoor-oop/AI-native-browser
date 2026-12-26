#requires -Version 5.1
<#
.SYNOPSIS
Install WebLens for Windows: virtual environment, browser extra, Chromium and a
Start Menu shortcut that opens the tray icon and live AI activity dashboard.

.DESCRIPTION
Run this from a checkout of the repository:

    powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1

It creates a private virtual environment under %LOCALAPPDATA%\WebLens\venv,
installs this checkout with the browser extra (Playwright), downloads Chromium
for Playwright, and creates "WebLens" in the Start Menu. Nothing is written to
the repository except normal Python build metadata.

After install:
  * start the tray + dashboard + browser MCP tools:  weblens tray
    (or click "WebLens" in the Start Menu)
  * optional: point the built-in goal runner at a local LLM:
      setx WEBLENS_LLM_BASE_URL "http://127.0.0.1:11434/v1"
      setx WEBLENS_LLM_MODEL "qwen2.5:7b"
    then run:  weblens agent "Summarize the first heading" --url https://example.com

.PARAMETER InstallDir
Where the virtual environment lives. Default: %LOCALAPPDATA%\WebLens.

.PARAMETER SkipBrowser
Install without Playwright/Chromium (core search/extract tools only).

.PARAMETER NoShortcut
Do not create the Start Menu shortcut.

.PARAMETER DesktopShortcut
Also create a Desktop shortcut.
#>
[CmdletBinding()]
param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA 'WebLens'),
    [switch]$SkipBrowser,
    [switch]$NoShortcut,
    [switch]$DesktopShortcut
)

$ErrorActionPreference = 'Stop'

function Find-Python {
    $candidates = @(
        @{ Exe = 'py'; Args = @('-3') },
        @{ Exe = 'python'; Args = @() }
    )
    foreach ($candidate in $candidates) {
        $cmd = Get-Command $candidate.Exe -ErrorAction SilentlyContinue
        if (-not $cmd) { continue }
        try {
            $probe = @('-c', 'import sys; print(1 if sys.version_info >= (3, 11) else 0)')
            $ok = & $candidate.Exe @($candidate.Args + $probe) 2>$null
        } catch {
            continue
        }
        if (($ok | Out-String).Trim() -eq '1') {
            return $candidate
        }
    }
    throw 'Python 3.11 or newer is required. Install it from https://www.python.org/downloads/ and run this script again.'
}

$repoRoot = Split-Path -Parent $PSScriptRoot
$fromSource = Test-Path (Join-Path $repoRoot 'pyproject.toml')
$repoUrl = 'https://github.com/Tusharkapoor-oop/AI-native-browser.git'

Write-Host "WebLens installer" -ForegroundColor Cyan
Write-Host "  install dir : $InstallDir"
Write-Host "  source      : $(if ($fromSource) { $repoRoot } else { $repoUrl })"

$python = Find-Python
$venv = Join-Path $InstallDir 'venv'
$venvPython = Join-Path $venv 'Scripts\python.exe'
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null

if (-not (Test-Path $venvPython)) {
    Write-Host 'Creating virtual environment...'
    & $python.Exe @($python.Args + @('-m', 'venv', $venv))
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the virtual environment.' }
}

Write-Host 'Installing WebLens...'
& $venvPython -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { throw 'Could not upgrade pip.' }

if ($fromSource) {
    $spec = if ($SkipBrowser) { '.' } else { '.[browser]' }
    Push-Location $repoRoot
    try {
        & $venvPython -m pip install -e $spec
    } finally {
        Pop-Location
    }
} else {
    $spec = if ($SkipBrowser) { "ai-native-browser @ git+$repoUrl" } else { "ai-native-browser[browser] @ git+$repoUrl" }
    & $venvPython -m pip install $spec
}
if ($LASTEXITCODE -ne 0) { throw 'WebLens installation failed.' }

if (-not $SkipBrowser) {
    Write-Host 'Downloading Chromium for Playwright (this can take a few minutes)...'
    & $venvPython -m playwright install chromium
    if ($LASTEXITCODE -ne 0) {
        Write-Warning 'Chromium download failed. Re-run: & "' + $venvPython + '" -m playwright install chromium'
    }
}

$weblensExe = Join-Path $venv 'Scripts\weblens.exe'
if (-not (Test-Path $weblensExe)) { throw "Install finished but $weblensExe is missing." }

if (-not $NoShortcut) {
    $shell = New-Object -ComObject WScript.Shell
    $targets = @()
    $targets += (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\WebLens.lnk')
    if ($DesktopShortcut) {
        $targets += (Join-Path ([Environment]::GetFolderPath('Desktop')) 'WebLens.lnk')
    }
    foreach ($lnkPath in $targets) {
        $lnk = $shell.CreateShortcut($lnkPath)
        $lnk.TargetPath = $weblensExe
        $lnk.Arguments = 'tray'
        $lnk.WorkingDirectory = $InstallDir
        $lnk.Description = 'WebLens - tray icon, live AI activity dashboard and browser MCP tools'
        $lnk.IconLocation = "$weblensExe,0"
        $lnk.Save()
        Write-Host "Shortcut created: $lnkPath"
    }
}

Write-Host ''
Write-Host 'WebLens is installed.' -ForegroundColor Green
Write-Host "  tray + dashboard : & '$weblensExe' tray"
Write-Host "  one-shot goal    : & '$weblensExe' agent 'Summarize the first heading' --url https://example.com"
Write-Host "  diagnostics      : & '$weblensExe' doctor"
Write-Host ''
Write-Host 'For the built-in goal runner, point it at any OpenAI-compatible endpoint (Ollama, LM Studio, llama.cpp, vLLM):'
Write-Host '  setx WEBLENS_LLM_BASE_URL "http://127.0.0.1:11434/v1"'
Write-Host '  setx WEBLENS_LLM_MODEL "qwen2.5:7b"'
Write-Host 'Open a new terminal after setx. A hosted endpoint also needs WEBLENS_LLM_API_KEY.'
Write-Host 'The tray icon may start in the Windows 11 overflow flyout (^ near the clock).'
