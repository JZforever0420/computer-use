# Windows x64. Run from any directory with powershell -File .\install.ps1
[CmdletBinding()]
param(
    [switch]$NoRegister,
    [string]$Config,
    [switch]$InstallSkill,
    [switch]$LocalUv
)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$existing = Get-Command uv.exe -ErrorAction SilentlyContinue
if ($existing -and !$LocalUv) {
    $versionOutput = & $existing.Source --version
    if ($versionOutput -notmatch '^uv (\d+\.\d+\.\d+)' -or [version]$Matches[1] -lt [version]'0.11.20') {
        $LocalUv = $true
    }
}
if ($existing -and !$LocalUv) {
    $uv = $existing.Source
} else {
    # Bootstrap even on a workstation without Python. Keep the tool private
    # to this checkout and verify the pinned PyPI wheel before extraction.
    $tools = Join-Path $root '.computer-use\tools'
    $uv = Join-Path $tools 'uv-0.11.20.exe'
    if (!(Test-Path -LiteralPath $uv)) {
        New-Item -ItemType Directory -Path $tools -Force | Out-Null
        $url = 'https://files.pythonhosted.org/packages/66/35/c9ee48cdce11f5cdac9e2be41a5446bae7382cde18d2ce1050bcd81dc05a/uv-0.11.20-py3-none-win_amd64.whl'
        $sha = '4836044213bb23a3be1f5550db340d3a19babe1dfc3ca1313544e8b614085ce9'
        $wheel = Join-Path $tools 'uv-0.11.20.whl'
        $ProgressPreference = 'SilentlyContinue'
        Invoke-WebRequest -Uri $url -OutFile $wheel -UseBasicParsing
        if ((Get-FileHash -LiteralPath $wheel -Algorithm SHA256).Hash -ne $sha) {
            throw 'Invalid uv wheel checksum'
        }
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $zip = [IO.Compression.ZipFile]::OpenRead($wheel)
        try {
            $exe = $zip.Entries | Where-Object Name -eq 'uv.exe' | Select-Object -First 1
            [IO.Compression.ZipFileExtensions]::ExtractToFile($exe, $uv)
        } finally {
            $zip.Dispose()
            Remove-Item -LiteralPath $wheel
        }
    }
}
$oldProjectEnvironment = $env:UV_PROJECT_ENVIRONMENT
Push-Location -LiteralPath $root
try {
    $env:UV_PROJECT_ENVIRONMENT = Join-Path $root '.venv'
    & $uv sync --locked --python 3.12 --inexact
    if ($LASTEXITCODE) { throw 'Could not install the Python runtime and dependencies' }
    $options = @()
    if ($NoRegister) { $options += '--no-register' }
    if ($InstallSkill) { $options += '--install-skill' }
    if ($Config) { $options += @('--config', $Config) }
    & '.\.venv\Scripts\python.exe' -I -X utf8 scripts/setup_claude.py @options
    if ($LASTEXITCODE) { throw 'MCP setup failed' }
} finally {
    $env:UV_PROJECT_ENVIRONMENT = $oldProjectEnvironment
    Pop-Location
}
