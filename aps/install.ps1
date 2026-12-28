# DEPRECATED: the installer now lives at the repository root and installs the
# full stack (shared database + PIS + APS) as one Compose project.
#
# This shim forwards every argument to the root installer:
#   aps\install.ps1 [--check|--dry-run|--verify-only|--build]

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Definition)

Write-Host "[INFO] aps\install.ps1 is deprecated; delegating to the root installer."
Write-Host "[INFO] (the shared pis_postgres-data volume is now canonical.)"
Write-Host

& (Join-Path $Root 'install.ps1') @args
exit $LASTEXITCODE
