#Requires -Version 7.2
<#
Exercise the release installer on a disposable GitHub-hosted Windows runner.
Locally, build with -SmokeId ([guid]::NewGuid().ToString('N')) and pass the
same ID here. That build has separate registration and no Start menu shortcut.
All installs are silent and omit /UPDATE so the application never starts.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $InstallerPath,
    [string] $ExePath = 'dist/UsageMonitorForClaudeAndCodex.exe',
    [ValidatePattern('\A[a-f0-9]{32}\z')] [string] $SmokeId
)

$ErrorActionPreference = 'Stop'
$product = 'Usage Monitor for Claude and Codex'
$identity = 'UsageMonitorForClaudeAndCodex'
$id = $identity
$description = "$product Setup"
if ($SmokeId) {
    $id = "MonitorSmoke$SmokeId"
    $description = "Monitor test $SmokeId"
} elseif ($env:GITHUB_ACTIONS -cne 'true' -or $env:RUNNER_ENVIRONMENT -cne 'github-hosted' -or $env:RUNNER_OS -cne 'Windows') {
    throw 'Local smoke tests require an installer built with a unique -SmokeId and the same -SmokeId here.'
}

$setup = Get-Item -LiteralPath $InstallerPath
$portable = Get-Item -LiteralPath $ExePath
$version = $portable.VersionInfo.FileVersionRaw
if ($setup.VersionInfo.FileDescription.TrimEnd() -cne $description -or $setup.VersionInfo.FileVersionRaw -ne $version -or
    $portable.VersionInfo.OriginalFilename -cne "$identity.exe") {
    throw 'Installer identity, smoke ID or executable version mismatch. Refusing to install.'
}
$expectedHash = (Get-FileHash -LiteralPath $portable.FullName).Hash
$registration = "HKCU:\Software\$id"
$uninstallKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\${id}_is1"
$shortcut = Join-Path ([Environment]::GetFolderPath('Programs')) "$product.lnk"
if ((Test-Path -LiteralPath $registration) -or (Test-Path -LiteralPath $uninstallKey) -or
    (-not $SmokeId -and (Test-Path -LiteralPath $shortcut))) {
    throw 'Found an existing installation or shortcut. Refusing to overwrite it.'
}

$build = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../../build'))
$root = (New-Item -ItemType Directory -Path (Join-Path $build "installer-smoke-$([guid]::NewGuid().ToString('N'))")).FullName
$target = Join-Path $root 'Installed monitor'
$installed = Join-Path $target "$identity.exe"
$uninstaller = Join-Path $target 'unins000.exe'
$settings = Join-Path $target 'usage-monitor-settings.json'
$log = Join-Path $target 'usage-monitor-for-claude-and-codex.log'
$silent = '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART'
$installArgs = $silent + '/SP-' + '/NOCLOSEAPPLICATIONS' + ('/DIR="' + $target + '"')

function Invoke-InstallerProcess([string] $Path, [string[]] $Arguments, [int] $ExpectedExit = 0) {
    $process = Start-Process -FilePath $Path -ArgumentList $Arguments -WindowStyle Hidden -PassThru -Wait
    if ($process.ExitCode -ne $ExpectedExit) {
        throw "Expected exit $ExpectedExit from $Path, got $($process.ExitCode)."
    }
}

function Assert-InstalledMonitor([int] $UpdateChoice) {
    $state = Get-ItemProperty -LiteralPath $registration
    $entry = Get-ItemProperty -LiteralPath $uninstallKey
    if ($state.InstallDir -ne $target -or $state.CheckForAppUpdates -ne $UpdateChoice -or
        $entry.DisplayVersion -ne $version.ToString(3) -or $entry.DisplayName -ne $product -or
        -not (Test-Path -LiteralPath $uninstaller -PathType Leaf) -or
        (-not $SmokeId -and -not (Test-Path -LiteralPath $shortcut -PathType Leaf)) -or
        (Get-FileHash -LiteralPath $installed).Hash -ne $expectedHash) {
        throw 'Incorrect installation, registration, update preference or application bytes.'
    }
}

function Assert-PreservedFiles {
    if ([IO.File]::ReadAllText($settings) -cne '{"language":"en"}' -or [IO.File]::ReadAllText($log) -cne 'smoke') {
        throw 'Installation changed user settings or logs.'
    }
}

try {
    # Use the Windows .NET Framework compiler to create an inert, older PE.
    # This exercises version replacement without modifying a signed binary.
    $fixture = Join-Path $root "$identity.exe"
    $source = Join-Path $root 'fixture.cs'
    [IO.File]::WriteAllText($source, '[assembly: System.Reflection.AssemblyFileVersion("0.0.0.1")] class Fixture { static void Main() {} }')
    & "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe" /nologo /target:winexe "/out:$fixture" $source
    if ($LASTEXITCODE -ne 0 -or (Get-Item -LiteralPath $fixture).VersionInfo.FileVersionRaw -ge $version) {
        throw 'Failed to prepare the older executable fixture.'
    }

    Invoke-InstallerProcess $setup.FullName $installArgs
    Assert-InstalledMonitor 0
    [IO.File]::WriteAllText($settings, '{"language":"en"}')
    [IO.File]::WriteAllText($log, 'smoke')
    Set-ItemProperty -LiteralPath $registration -Name CheckForAppUpdates -Value 1

    # Inno exit 7 means PrepareToInstall refused the busy target.
    $lock = [IO.File]::Open($installed, 'Open', 'Read', 'Read')
    try {
        Invoke-InstallerProcess $setup.FullName $installArgs 7
    } finally {
        $lock.Dispose()
    }
    Assert-InstalledMonitor 1
    Assert-PreservedFiles

    Copy-Item -LiteralPath $fixture -Destination $installed -Force
    Invoke-InstallerProcess $setup.FullName $installArgs
    Assert-InstalledMonitor 1
    Assert-PreservedFiles

    Invoke-InstallerProcess $uninstaller $silent
    foreach ($path in @($installed, $uninstaller, $registration, $uninstallKey)) {
        if (Test-Path -LiteralPath $path) { throw "Uninstall left $path behind." }
    }
    if (-not $SmokeId -and (Test-Path -LiteralPath $shortcut)) { throw 'Uninstall left the Start menu shortcut behind.' }
    Assert-PreservedFiles
    Write-Host 'Installation, locked-target rejection, upgrade, settings and log preservation, and uninstall passed.'
} finally {
    if (Test-Path -LiteralPath $uninstaller -PathType Leaf) {
        Invoke-InstallerProcess $uninstaller $silent
    }
    if ([IO.Path]::GetDirectoryName($root) -eq $build -and [IO.Path]::GetFileName($root) -cmatch '^installer-smoke-[0-9a-f]{32}$') {
        Remove-Item -LiteralPath $root -Recurse -Force
    }
}
