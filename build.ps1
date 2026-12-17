param(
    [string]$Python = "python"
)

$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Push-Location $here
try {
    & $Python -m pip install -r requirements.txt pyinstaller
    if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
    & $Python -m PyInstaller --noconfirm --clean --onefile `
        --name WeChatMomentsCleaner `
        --distpath (Join-Path $here "dist") `
        --workpath (Join-Path $env:TEMP "wxcleaner_build") `
        --specpath (Join-Path $env:TEMP "wxcleaner_spec") `
        standalone.py
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }
    Move-Item -Force (Join-Path $here "dist\WeChatMomentsCleaner.exe") (Join-Path $here "dist\WeChatMomentsCleanerCLI.exe")
    & $Python -m PyInstaller --noconfirm --clean --windowed --onefile `
        --name WeChatMomentsCleaner `
        --distpath (Join-Path $here "dist") `
        --workpath (Join-Path $env:TEMP "wxcleaner_gui_build") `
        --specpath (Join-Path $env:TEMP "wxcleaner_gui_spec") `
        gui.py
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller GUI failed" }
    Write-Host "`nBuild OK:"
    Write-Host "  GUI: $(Join-Path $here 'dist\WeChatMomentsCleaner.exe')"
    Write-Host "  CLI: $(Join-Path $here 'dist\WeChatMomentsCleanerCLI.exe')"
} finally {
    Pop-Location
}
