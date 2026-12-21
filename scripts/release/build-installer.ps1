# Build the per-user installer from the exact portable EXE supplied by the release job.
[CmdletBinding()]
param(
    [string]$ExePath = 'dist\UsageMonitorForClaudeAndCodex.exe',
    [ValidatePattern('^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$')][string]$Version,
    [string]$OutputDir = 'dist',
    [ValidatePattern('^[a-f0-9]{32}$')][string]$SmokeId
)
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path -LiteralPath "$PSScriptRoot\..\..").Path
$exe = Get-Item -LiteralPath $ExePath
$fileVersion = $exe.VersionInfo.FileVersionRaw
if (-not $Version) { $Version = $fileVersion.ToString(3) }
if ($fileVersion -ne [version]"$Version.0" -or $exe.VersionInfo.ProductVersionRaw -ne $fileVersion -or
    $exe.VersionInfo.OriginalFilename -ne 'UsageMonitorForClaudeAndCodex.exe') {
    throw 'The executable identity or version does not match the combined release.'
}

# Keep the toolchain portable. Verify the official distribution before executing or extracting it.
$toolDir = (New-Item -ItemType Directory -Force -Path "$repo\build\inno-tooling").FullName
$bootstrap = Join-Path $toolDir 'innosetup-7.1.1-x64.exe'
if (-not (Test-Path -LiteralPath $bootstrap)) {
    Invoke-WebRequest -Uri 'https://github.com/jrsoftware/issrc/releases/download/is-7_1_1/innosetup-7.1.1-x64.exe' -OutFile $bootstrap
}
if ((Get-FileHash -LiteralPath $bootstrap -Algorithm SHA256).Hash -ne '8a5a6711c3766a6e5fb74f280ba0e3551e719ce94538d901fdbd1f8f9920b3f0') {
    throw 'Inno Setup distribution hash mismatch.'
}
$compilerDir = Join-Path $toolDir ([guid]::NewGuid().ToString('N'))
$bootstrapArgs = '/PORTABLE=1', '/CURRENTUSER', '/VERYSILENT', '/SP-', '/SUPPRESSMSGBOXES',
    '/NORESTART', '/NOICONS', '/NOCLOSEAPPLICATIONS', ('/DIR="' + $compilerDir + '"')
try {
    $process = Start-Process -FilePath $bootstrap -ArgumentList $bootstrapArgs -WindowStyle Hidden -PassThru -Wait
    if ($process.ExitCode -ne 0) { throw "Inno Setup extraction failed ($($process.ExitCode))." }

    $output = (New-Item -ItemType Directory -Force -Path $OutputDir).FullName
    $arguments = '--quiet-progress', '--no-ide-signtools', "--define=AppExe=$($exe.FullName)", "--define=AppVersion=$Version", "--output-dir=$output"
    if ($SmokeId) { $arguments += "--define=SmokeId=$SmokeId" }
    & "$compilerDir\ISCC.exe" @arguments "$repo\installer\usage-monitor.iss"
    if ($LASTEXITCODE -ne 0) { throw "Inno Setup compilation failed ($LASTEXITCODE)." }
} finally {
    if (Test-Path -LiteralPath $compilerDir -PathType Container) {
        $extraction = Get-Item -LiteralPath $compilerDir
        if ($extraction.Parent.FullName -eq $toolDir -and $extraction.Name -cmatch '^[0-9a-f]{32}$' -and -not $extraction.LinkType) {
            Remove-Item -LiteralPath $extraction.FullName -Recurse -Force
        }
    }
}
$setup = Get-Item -LiteralPath "$output\UsageMonitorForClaudeAndCodex-Setup.exe"
if ($setup.VersionInfo.FileVersionRaw -ne $fileVersion) { throw 'Installer version does not match the executable.' }
Write-Host "Built $($setup.FullName) ($Version)."
