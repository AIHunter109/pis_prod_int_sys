# Root installer entry point (Windows PowerShell 5.1+ / PowerShell 7+).
#
#   .\install.ps1              install / update PIS + APS + shared database
#   .\install.ps1 --check      preflight only
#   .\install.ps1 --dry-run    print the plan, change nothing
#   .\install.ps1 --verify-only
#
# All logic lives in scripts\install.py (Python 3.10+ standard library).

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $MyInvocation.MyCommand.Definition

# Keep console output ASCII-safe on legacy code pages; the installer itself
# writes UTF-8 to install.log regardless.
try { [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false) } catch { }

function Test-PythonCandidate {
    param([string]$Command)
    $resolved = Get-Command $Command -ErrorAction SilentlyContinue
    if (-not $resolved) { return $false }
    # The Windows "python"/"py" aliases can be Microsoft Store stubs that
    # exit non-zero (or open the Store) instead of running Python. Only
    # accept interpreters that actually answer --version.
    if ($Command -eq 'py') {
        & py -3 --version *> $null
        return ($LASTEXITCODE -eq 0)
    }
    # A bare "python" that is a 0-byte Store alias exits with code 9009.
    & $Command --version *> $null
    return ($LASTEXITCODE -eq 0)
}

$Python = $null
foreach ($candidate in @('python', 'python3', 'py')) {
    if (Test-PythonCandidate $candidate) { $Python = $candidate; break }
}
if (-not $Python) {
    Write-Error "Python 3.10+ not found. Install it from https://www.python.org/downloads/ (tick 'Add to PATH') or via 'winget install Python.Python.3.12', then re-run."
    exit 1
}

& $Python (Join-Path $Root 'scripts\install.py') @args
exit $LASTEXITCODE