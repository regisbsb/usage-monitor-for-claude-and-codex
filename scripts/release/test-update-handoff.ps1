#Requires -Version 7.2
<# Test the real Setup /UPDATE path with two inert, versioned argument recorders. #>
[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$smokeId = [guid]::NewGuid().ToString('N')
$id = "MonitorSmoke$smokeId"
$registration = "HKCU:\Software\$id"
$uninstallKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\${id}_is1"
if ((Test-Path -LiteralPath $registration) -or (Test-Path -LiteralPath $uninstallKey)) {
    throw 'Smoke registration already exists. Refusing to reuse it.'
}

$repo = (Resolve-Path -LiteralPath "$PSScriptRoot/../..").Path
$build = Join-Path $repo 'build'
$root = (New-Item -ItemType Directory -Path (Join-Path $build "handoff-$smokeId")).FullName
$target = Join-Path $root 'Installed monitor'
$name = 'UsageMonitorForClaudeAndCodex'
$installed = Join-Path $target "$name.exe"
$record = Join-Path $target 'restart.txt'
$uninstaller = Join-Path $target 'unins000.exe'
$silent = '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART'
$installArgs = $silent + '/SP-' + ('/DIR="' + $target + '"')
$updateArgs = $installArgs + '/UPDATE'

function New-FixtureInstaller([string] $Version) {
    $dir = (New-Item -ItemType Directory -Path (Join-Path $root $Version)).FullName
    $source = Join-Path $dir 'fixture.cs'
    $exe = Join-Path $dir "$name.exe"
    [IO.File]::WriteAllText($source, @"
using System;
using System.IO;
[assembly: System.Reflection.AssemblyFileVersion("$Version.0")]
[assembly: System.Reflection.AssemblyInformationalVersion("$Version.0")]
class Fixture {
    static void Main(string[] args) {
        File.AppendAllLines(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "restart.txt"), args);
    }
}
"@)
    & "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe" /nologo /target:winexe "/out:$exe" $source
    if ($LASTEXITCODE -ne 0) { throw "Could not compile the $Version fixture." }
    & "$root/scripts/release/build-installer.ps1" -ExePath $exe -Version $Version -OutputDir $dir -SmokeId $smokeId | Out-Host
    $setup = Get-Item -LiteralPath "$dir/$name-Setup.exe"
    if ($setup.VersionInfo.FileDescription.TrimEnd() -cne "Monitor test $smokeId") {
        throw 'Refusing to run an installer without the isolated test identity.'
    }
    return @{ Setup = $setup.FullName; Exe = $exe; Hash = (Get-FileHash -LiteralPath $exe).Hash }
}

function Invoke-FixtureSetup([string] $Path, [string[]] $Arguments, [int] $ExpectedExit = 0) {
    # Wait for descendants as well. Setup launches the recorder with nowait.
    $process = Start-Process -FilePath $Path -ArgumentList $Arguments -WindowStyle Hidden -Wait -PassThru
    if ($process.ExitCode -ne $ExpectedExit) {
        throw "Expected exit $ExpectedExit from $Path, got $($process.ExitCode)."
    }
}

function Assert-NoRelaunch([string] $Hash) {
    if ((Test-Path -LiteralPath $record) -or (Get-FileHash -LiteralPath $installed).Hash -ne $Hash) {
        throw 'Unexpected launch or replacement of the installed fixture.'
    }
}

$savedClaude = $env:CLAUDE_CONFIG_DIR
$savedCodex = $env:CODEX_HOME
$savedVerbose = $env:USAGE_MONITOR_UPDATE_VERBOSE
try {
    # Keep both portable compiler extractions and all setup outputs inside this run.
    $null = New-Item -ItemType Directory -Path "$root/scripts/release", "$root/installer", "$root/build/inno-tooling", $target
    Copy-Item -LiteralPath "$PSScriptRoot/build-installer.ps1" -Destination "$root/scripts/release"
    Copy-Item -LiteralPath "$repo/installer/usage-monitor.iss" -Destination "$root/installer"
    Copy-Item -LiteralPath "$repo/usage_monitor.ico" -Destination $root
    if (Test-Path -LiteralPath "$build/inno-tooling") {
        Get-ChildItem -LiteralPath "$build/inno-tooling" -File -Filter 'innosetup-*-x64.exe' | Copy-Item -Destination "$root/build/inno-tooling"
    }
    $old = New-FixtureInstaller '1.0.0'
    $new = New-FixtureInstaller '1.0.1'
    $env:CLAUDE_CONFIG_DIR = (New-Item -ItemType Directory -Path "$root/Claude settings").FullName
    $env:CODEX_HOME = (New-Item -ItemType Directory -Path "$root/Codex home").FullName

    # An older portable copy at the requested path must not authorize an update.
    Copy-Item -LiteralPath $old.Exe -Destination $installed
    Invoke-FixtureSetup $new.Setup $updateArgs 7
    Assert-NoRelaunch $old.Hash
    if ((Test-Path -LiteralPath $registration) -or (Test-Path -LiteralPath $uninstallKey)) {
        throw 'An unregistered copy acquired an installation record.'
    }
    Remove-Item -LiteralPath $installed

    foreach ($flag in '1', '0') {
        $env:USAGE_MONITOR_UPDATE_VERBOSE = $flag
        Invoke-FixtureSetup $old.Setup $installArgs
        Assert-NoRelaunch $old.Hash
        if ((Get-ItemPropertyValue -LiteralPath $registration -Name InstallDir) -ne $target) {
            throw 'Test installation registered an unexpected directory.'
        }
        Invoke-FixtureSetup $new.Setup $updateArgs
        $expected = "--claude-config-dir=$env:CLAUDE_CONFIG_DIR", "--codex-home=$env:CODEX_HOME"
        if ($flag -eq '1') { $expected += '--verbose' }
        if ((Get-FileHash -LiteralPath $installed).Hash -ne $new.Hash -or
            ([IO.File]::ReadAllLines($record) -join "`n") -cne ($expected -join "`n")) {
            throw "Incorrect updated fixture or restart arguments with verbosity $flag."
        }
        Remove-Item -LiteralPath $record
        Invoke-FixtureSetup $new.Setup $updateArgs 7
        Assert-NoRelaunch $new.Hash
        Invoke-FixtureSetup $uninstaller $silent
        foreach ($path in @($installed, $uninstaller, $registration, $uninstallKey)) {
            if (Test-Path -LiteralPath $path) { throw "Uninstall left $path behind." }
        }
    }
    Write-Host 'Update handoff passed for both verbosity settings, paths with spaces, same-version and unregistered-copy refusal.'
} finally {
    $env:CLAUDE_CONFIG_DIR = $savedClaude
    $env:CODEX_HOME = $savedCodex
    $env:USAGE_MONITOR_UPDATE_VERBOSE = $savedVerbose
    if (Test-Path -LiteralPath $uninstaller -PathType Leaf) {
        Invoke-FixtureSetup $uninstaller $silent
    }
    if ([IO.Path]::GetDirectoryName($root) -eq $build -and [IO.Path]::GetFileName($root) -ceq "handoff-$smokeId") {
        Remove-Item -LiteralPath $root -Recurse -Force
    }
}
