# Copy a tagged GrainHR version onto the shared drive. Refuses to run with uncommitted changes.
param(
    [string]$Destination = $env:GRAINHR_DEST
)
$ErrorActionPreference = "Stop"
if (-not $Destination) { Write-Error "Pass -Destination or set GRAINHR_DEST." }
$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $root
$dirty = git status --porcelain
if ($dirty) {
    Write-Error "Commit or stash changes before releasing."
}
$version = (Get-Content "$root\VERSION" -Raw).Trim()
# Run the full demo test suite (single source of truth in tools/test.ps1).
& "$root\tools\test.ps1"
if ($LASTEXITCODE -ne 0) { Write-Error "Tests failed." }
git tag "v$version"
New-Item -ItemType Directory -Force -Path "$Destination\app" | Out-Null
New-Item -ItemType Directory -Force -Path "$Destination\_releases" | Out-Null
if (Test-Path "$Destination\app\VERSION") {
    $previous = (Get-Content "$Destination\app\VERSION" -Raw).Trim()
    $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
    robocopy "$Destination\app" "$Destination\_releases\$previous-$stamp" /MIR /NFL /NDL /NJH /NJS | Out-Null
}
robocopy $root "$Destination\app" /MIR /XD .git data months demo daka_inbox Oct_2026 templates _packages _tmp fixtures_private __pycache__ /XF company.toml local.bat *.xlsx *.csv *.docx /NFL /NDL /NJH /NJS | Out-Null
$utf8 = New-Object System.Text.UTF8Encoding $false
[System.IO.File]::WriteAllText("$Destination\app\VERSION", ($version.Trim() + "`n"), $utf8)
Write-Output "Released GrainHR $version to $Destination\app"
