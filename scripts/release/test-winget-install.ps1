#Requires -Version 7.2
<#
Exercise the generated WinGet manifest on a disposable Windows runner. Pass
the previous release to test adoption of an existing direct Setup install.
Both releases must be immutable. Neither install should launch the monitor.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $ManifestDir,
    [Parameter(Mandatory)] [ValidatePattern('\A(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}\z')] [string] $Version,
    [ValidatePattern('\A(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}\z')] [string] $PreviousVersion
)

$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -cne 'true' -or $env:RUNNER_ENVIRONMENT -cne 'github-hosted' -or $env:RUNNER_OS -cne 'Windows') {
    throw 'WinGet installation tests require a disposable GitHub-hosted Windows runner.'
}
if ($PreviousVersion -and [version] $PreviousVersion -ge [version] $Version) {
    throw 'The direct installation must be older than the WinGet candidate.'
}

$repo = 'regisbsb/usage-monitor-for-claude-and-codex'
$identity = 'UsageMonitorForClaudeAndCodex'
$product = 'Usage Monitor for Claude and Codex'
$registration = "HKCU:\Software\$identity"
$uninstallKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\${identity}_is1"
$shortcut = Join-Path ([Environment]::GetFolderPath('Programs')) "$product.lnk"
$directory = Join-Path $env:LOCALAPPDATA "Programs/$identity"
$installed = Join-Path $directory "$identity.exe"
$uninstaller = Join-Path $directory 'unins000.exe'
$settings = Join-Path $directory 'usage-monitor-settings.json'
$log = Join-Path $directory 'usage-monitor-for-claude-and-codex.log'

function Assert-NoInstallation {
    foreach ($path in @($registration, $uninstallKey, $installed, $uninstaller, $shortcut)) {
        if (Test-Path -LiteralPath $path) { throw "Unexpected installation or uninstall residue at $path." }
    }
    if (Get-Process -Name $identity -ErrorAction SilentlyContinue) { throw 'Found a running monitor.' }
}

function Get-ReleaseFiles([string] $Number) {
    $json = gh release view "v$Number" --repo $repo --json tagName,isDraft,isPrerelease,isImmutable,assets
    if ($LASTEXITCODE -ne 0) { throw "Cannot read release v$Number." }
    $release = $json | ConvertFrom-Json
    if ($release.tagName -cne "v$Number" -or $release.isDraft -ne $false -or $release.isPrerelease -ne $false -or $release.isImmutable -ne $true) {
        throw "Expected an immutable stable release for v$Number."
    }
    $files = @{}
    foreach ($name in @("$identity-Setup.exe", "$identity.exe")) {
        $matchesForName = @($release.assets | Where-Object { $_.name -ceq $name })
        $asset = $matchesForName[0]
        if ($matchesForName.Count -ne 1 -or $asset.state -cne 'uploaded' -or $asset.size -le 0 -or
            $asset.url -cne "https://github.com/$repo/releases/download/v$Number/$name" -or $asset.digest -cnotmatch '^sha256:[0-9a-f]{64}$') {
            throw "Missing or invalid v$Number asset $name."
        }
        $files[$name] = $asset
    }
    return $files
}

function Assert-InstalledMonitor([string] $Number, [string] $Digest, [int] $UpdateChoice) {
    $state = Get-ItemProperty -LiteralPath $registration
    $entry = Get-ItemProperty -LiteralPath $uninstallKey
    if ($state.InstallDir -ne $directory -or $state.CheckForAppUpdates -ne $UpdateChoice -or
        $entry.DisplayVersion -cne $Number -or $entry.DisplayName -cne $product -or $entry.Publisher -cne 'Usage Monitor contributors' -or
        -not (Test-Path -LiteralPath $shortcut -PathType Leaf) -or -not (Test-Path -LiteralPath $uninstaller -PathType Leaf) -or
        (Get-Item -LiteralPath $installed).VersionInfo.FileVersionRaw -ne [version] "$Number.0" -or
        "sha256:$((Get-FileHash -LiteralPath $installed).Hash)" -ne $Digest) {
        throw "Unexpected v$Number application bytes, registration or update preference."
    }
    if (Get-Process -Name $identity -ErrorAction SilentlyContinue) { throw 'Silent installation launched the monitor.' }
}

function Assert-PreservedFiles {
    if ([IO.File]::ReadAllText($settings) -cne '{"language":"en"}' -or [IO.File]::ReadAllText($log) -cne 'WinGet smoke') {
        throw 'Upgrade or uninstall changed the existing settings or log.'
    }
}

function Invoke-Manifest([string] $Operation) {
    Write-Host "Starting WinGet $Operation."
    $arguments = @($Operation, '--manifest', (Resolve-Path -LiteralPath $ManifestDir).Path, '--scope', 'user', '--silent',
        '--disable-interactivity', '--accept-source-agreements')
    $setupLog = Join-Path $env:RUNNER_TEMP "setup-$Operation.log"
    if ($Operation -ne 'uninstall') { $arguments += '--log', $setupLog }
    $start = [Diagnostics.ProcessStartInfo]::new('winget.exe')
    foreach ($argument in $arguments) { $start.ArgumentList.Add($argument) }
    $process = [Diagnostics.Process]::Start($start)
    if (-not $process.WaitForExit(120000)) {
        Get-Process | Where-Object { $_.MainWindowTitle -or $_.Name -match 'winget|UsageMonitor|setup|smartscreen|unins000|consent' } |
            Select-Object Name, Id, MainWindowTitle | Format-Table | Out-Host
        Get-CimInstance Win32_Process -Filter "Name LIKE '%UsageMonitor%' OR Name LIKE '%Setup.tmp' OR Name LIKE 'unins000%'" |
            Select-Object Name, CommandLine | Format-List | Out-Host
        if (Test-Path -LiteralPath $setupLog) { Get-Content -LiteralPath $setupLog -Tail 12 }
        throw "WinGet $Operation did not finish in two minutes."
    }
    if ($process.ExitCode -ne 0) { throw "WinGet $Operation failed with exit code $($process.ExitCode)." }
    if ($Operation -eq 'uninstall') {
        # The last Inno Setup helper can remove the original uninstaller after WinGet returns.
        $deadline = [datetime]::UtcNow.AddSeconds(10)
        while ((Test-Path -LiteralPath $uninstaller) -and [datetime]::UtcNow -lt $deadline) { Start-Sleep -Milliseconds 200 }
    }
}

Assert-NoInstallation
if (Test-Path -LiteralPath $directory) { throw 'Refusing to install over an existing monitor directory.' }
$candidate = Get-ReleaseFiles $Version
$setup = $candidate["$identity-Setup.exe"]
$portable = $candidate["$identity.exe"]
$manifest = Get-Content -LiteralPath (Join-Path $ManifestDir "regisbsb.$identity.installer.yaml")
if ($manifest -cnotcontains "PackageVersion: $Version" -or $manifest -cnotcontains "  InstallerUrl: $($setup.url)" -or
    $manifest -notcontains "  InstallerSha256: $($setup.digest.Substring(7))" -or $manifest -match '/UPDATE') {
    throw 'Expected the generated manifest for the published Setup executable without a WinSparkle handoff.'
}

$config = winget settings export --disable-interactivity
if ($LASTEXITCODE -ne 0) { throw 'Cannot read WinGet settings.' }
$localEnabled = ($config | ConvertFrom-Json).adminSettings.LocalManifestFiles
if ($localEnabled -isnot [bool]) { throw 'Unknown LocalManifestFiles setting.' }
try {
    if (-not $localEnabled) {
        winget settings --enable LocalManifestFiles --disable-interactivity
        if ($LASTEXITCODE -ne 0) { throw 'Cannot enable local manifests on this runner.' }
    }
    Invoke-Manifest install
    Assert-InstalledMonitor $Version $portable.digest 0
    Invoke-Manifest uninstall
    Assert-NoInstallation
    Write-Host "Clean WinGet installation and uninstall of v$Version passed."

    if ($PreviousVersion) {
        $previous = Get-ReleaseFiles $PreviousVersion
        $oldSetup = $previous["$identity-Setup.exe"]
        $download = Join-Path $env:RUNNER_TEMP $oldSetup.name
        gh release download "v$PreviousVersion" --repo $repo --pattern $oldSetup.name --dir $env:RUNNER_TEMP
        if ($LASTEXITCODE -ne 0 -or (Get-Item -LiteralPath $download).Length -ne $oldSetup.size -or
            "sha256:$((Get-FileHash -LiteralPath $download).Hash)" -ne $oldSetup.digest) {
            throw 'The previous installer download failed verification.'
        }
        gh release verify-asset "v$PreviousVersion" $download --repo $repo
        if ($LASTEXITCODE -ne 0) { throw 'Previous installer attestation verification failed.' }
        $arguments = '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/SP-'
        $process = Start-Process -FilePath $download -ArgumentList $arguments -WindowStyle Hidden -Wait -PassThru
        if ($process.ExitCode -ne 0) { throw "Previous installer failed with exit code $($process.ExitCode)." }
        Assert-InstalledMonitor $PreviousVersion $previous["$identity.exe"].digest 0
        # Simulate a later opt-in so replaying the original Setup tasks would lose the user's choice.
        Set-ItemProperty -LiteralPath $registration -Name CheckForAppUpdates -Value 1
        [IO.File]::WriteAllText($settings, '{"language":"en"}')
        [IO.File]::WriteAllText($log, 'WinGet smoke')
        Invoke-Manifest upgrade
        Assert-InstalledMonitor $Version $portable.digest 1
        Assert-PreservedFiles
        Invoke-Manifest uninstall
        Assert-NoInstallation
        Assert-PreservedFiles
        Write-Host "Upgrade from direct v$PreviousVersion Setup to WinGet v$Version, preservation of update choice, settings and log, and uninstall passed."
    }
} finally {
    if (-not $localEnabled) {
        winget settings --disable LocalManifestFiles --disable-interactivity
        if ($LASTEXITCODE -ne 0) { throw 'Cannot restore the local manifests setting.' }
    }
}
