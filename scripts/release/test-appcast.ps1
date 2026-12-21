#Requires -Version 7.2
<#
Exercise the real signer and verifier with a disposable key. Use a copy of
the versioned portable build in ordinary CI, or the final Setup EXE locally.
#>
[CmdletBinding()]
param([string] $InstallerPath = 'dist/UsageMonitorForClaudeAndCodex.exe')

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false  # Includes expected verification failures.
if ($env:WINSPARKLE_PRIVATE_KEY) { throw 'Run this test without release secrets.' }
$source = Get-Item -LiteralPath $InstallerPath
$version = $source.VersionInfo.FileVersionRaw.ToString(3)
$previousPublic = $env:WINSPARKLE_PUBLIC_KEY
$scratch = Join-Path $PSScriptRoot "../../build/appcast-test-$([guid]::NewGuid().ToString('N'))"
$root = [IO.Directory]::CreateDirectory($scratch).FullName
$private = Join-Path $root 'test.key'
$fixture = Join-Path $root 'UsageMonitorForClaudeAndCodex-Setup.exe'
$feed = Join-Path $root 'appcast.xml'
$notes = Join-Path $root 'notes.txt'
$tool = Join-Path $root 'winsparkle-tool.exe'
try {
    $cached = Join-Path $PSScriptRoot '../../build/winsparkle/WinSparkle-0.9.4.zip'
    if (Test-Path -LiteralPath $cached) { Copy-Item -LiteralPath $cached -Destination $root }
    & "$PSScriptRoot/prepare-winsparkle.ps1" -WorkingDirectory $root -ToolOnly
    $generated = & $tool generate-key --file $private
    if ($LASTEXITCODE -ne 0 -or ($generated -join ' ') -cnotmatch 'Public key: ([A-Za-z0-9+/]{43}=)') {
        throw 'Failed to prepare test key.'
    }
    $env:WINSPARKLE_PUBLIC_KEY = $Matches[1]
    & "$PSScriptRoot/prepare-winsparkle.ps1" -WorkingDirectory $root
    Copy-Item -LiteralPath $source.FullName -Destination $fixture
    [IO.File]::WriteAllText($notes, 'Check <b>safety</b> & UTF-8: résumé')
    $arguments = @{
        Version = $version
        InstallerPath = $fixture
        OutputPath = $feed
        WorkingDirectory = $root
        ReleaseNotesPath = $notes
    }
    $env:WINSPARKLE_PRIVATE_KEY = [IO.File]::ReadAllText($private)
    & "$PSScriptRoot/new-appcast.ps1" @arguments
    [xml] $document = Get-Content -LiteralPath $feed -Raw
    $namespace = 'http://www.andymatuschak.org/xml-namespaces/sparkle'
    $item = $document.rss.channel.item
    $enclosure = $item.enclosure
    $signature = $enclosure.GetAttribute('edSignature', $namespace)
    $url = "https://github.com/regisbsb/usage-monitor-for-claude-and-codex/releases/download/v$version/UsageMonitorForClaudeAndCodex-Setup.exe"
    if ($enclosure.url -cne $url -or [long] $enclosure.length -ne $source.Length -or
        $item.GetElementsByTagName('version', $namespace)[0].InnerText -cne "$version.0" -or
        $item.GetElementsByTagName('shortVersionString', $namespace)[0].InnerText -cne $version -or
        $enclosure.GetAttribute('os', $namespace) -cne 'windows-x64' -or
        $enclosure.HasAttribute('installerArguments', $namespace) -or
        $item.description -clike '*<b>*' -or
        [Net.WebUtility]::HtmlDecode($item.description) -cnotlike '*<b>safety</b> & UTF-8: résumé*') {
        throw 'Incorrect update metadata or unsafe release notes.'
    }

    & $tool verify -p $env:WINSPARKLE_PUBLIC_KEY -s $signature $fixture | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Appcast did not verify.' }
    python "$PSScriptRoot/test-verifier.py" $root
    if ($LASTEXITCODE -ne 0) { throw 'Runtime installer verification checks failed.' }
    & $tool verify -p $env:WINSPARKLE_PUBLIC_KEY -s $signature $fixture | Out-Null
    if ($LASTEXITCODE -ne 1) { throw 'Tampered installer was not rejected.' }

    Copy-Item -LiteralPath $source.FullName -Destination $fixture -Force
    [IO.File]::Delete($feed)
    & $tool generate-key --file $private | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Failed to generate mismatched signing key.' }
    $env:WINSPARKLE_PRIVATE_KEY = [IO.File]::ReadAllText($private)
    try {
        & "$PSScriptRoot/new-appcast.ps1" @arguments
        throw 'Mismatched private key was not rejected.'
    } catch {
        if ($_.Exception.Message -notlike '*failed verification with the bundled WinSparkle public key*') { throw }
    }
    if (Test-Path -LiteralPath $feed) { throw 'A mismatched key produced a feed.' }
    # Finish with a successful process exit code for the Actions PowerShell wrapper.
    & $tool verify -p $env:WINSPARKLE_PUBLIC_KEY -s $signature $source.FullName | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Source bytes changed during testing.' }
    Write-Host 'Signed feed, release notes, tamper rejection and key mismatch checks passed.'
} finally {
    $env:WINSPARKLE_PUBLIC_KEY = $previousPublic
    $env:WINSPARKLE_PRIVATE_KEY = $null
    [IO.File]::Delete($private)
    if ([IO.Path]::GetDirectoryName($root) -eq [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../../build')) -and
        [IO.Path]::GetFileName($root) -cmatch '^appcast-test-[0-9a-f]{32}$') {
        Remove-Item -LiteralPath $root -Force -Recurse
    }
}
