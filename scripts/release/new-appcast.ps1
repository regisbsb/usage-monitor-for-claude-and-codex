#Requires -Version 7.2
<#
Sign the final installer bytes and verify them with the application's public
key. Only this step needs WINSPARKLE_PRIVATE_KEY (the generated key file's
contents). The key never appears in the workflow arguments or release assets.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $Version,
    [string] $InstallerPath = 'dist/UsageMonitorForClaudeAndCodex-Setup.exe',
    [string] $OutputPath = 'dist/appcast.xml',
    [string] $ReleaseNotesPath,
    [string] $WorkingDirectory = (Join-Path $PSScriptRoot '../../build/winsparkle')
)

$ErrorActionPreference = 'Stop'
$privateKey = ([string] $env:WINSPARKLE_PRIVATE_KEY).Trim()
$env:WINSPARKLE_PRIVATE_KEY = $null
if ($privateKey -cnotmatch '^[A-Za-z0-9+/]{43}=$' -or
    [Convert]::ToBase64String([Convert]::FromBase64String($privateKey)) -cne $privateKey) {
    throw 'WINSPARKLE_PRIVATE_KEY must contain the key file produced by winsparkle-tool generate-key.'
}
if ($Version -cnotmatch '\A(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}\z' -or
    ($Version.Split('.') | Where-Object { [int] $_ -gt 65535 })) {
    throw 'A stable Windows release version X.Y.Z is required.'
}
$asset = 'UsageMonitorForClaudeAndCodex-Setup.exe'
$installer = Get-Item -LiteralPath $InstallerPath
if ($installer.Name -cne $asset -or $installer.Length -le 0 -or $installer.VersionInfo.FileVersionRaw -ne [version] "$Version.0") {
    throw 'Installer name, size or file version does not match the requested release.'
}
$output = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputPath)
if ([IO.Path]::GetFileName($output) -cne 'appcast.xml') { throw 'Expected appcast.xml as the output filename.' }
$tool = Join-Path $WorkingDirectory 'winsparkle-tool.exe'
$toolHash = '0c5412c481be6146313a2af46cce4a928913c94754763a75bb11ef15c9097cc3'
if ((Get-FileHash -LiteralPath $tool -Algorithm SHA256).Hash -ne $toolHash) {
    throw 'WinSparkle signing tool failed integrity verification.'
}
$publicKey = (Get-Content -LiteralPath (Join-Path $WorkingDirectory 'updates/winsparkle.pub') -Raw).Trim()
if ($publicKey -cnotmatch '^[A-Za-z0-9+/]{43}=$') { throw 'Invalid WinSparkle public key.' }

# The upstream tool requires a file. Use the runner's private temp folder and
# remove the file even if signing fails. Do not pass the secret to child processes.
$keyPath = [IO.Path]::GetTempFileName()
try {
    [IO.File]::WriteAllText($keyPath, $privateKey, [Text.Encoding]::ASCII)
    $privateKey = $null
    $signature = & $tool sign --private-key-file $keyPath $installer.FullName
    if ($LASTEXITCODE -ne 0 -or $signature -isnot [string] -or $signature -cnotmatch '^[A-Za-z0-9+/]{86}==$') {
        throw 'WinSparkle failed to produce an Ed25519 signature.'
    }
} finally {
    [IO.File]::Delete($keyPath)
}
& $tool verify --public-key $publicKey --signature $signature $installer.FullName | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'The signed installer failed verification with the bundled WinSparkle public key.' }

$releases = 'https://github.com/regisbsb/usage-monitor-for-claude-and-codex/releases'
$notes = "<sparkle:releaseNotesLink>$releases/tag/v$Version</sparkle:releaseNotesLink>"
if ($ReleaseNotesPath) {
    # WinSparkle renders the parsed item description as HTML, not plain text.
    $text = Get-Content -LiteralPath $ReleaseNotesPath -Raw -Encoding utf8
    $html = '<pre style="white-space: pre-wrap">' + [Net.WebUtility]::HtmlEncode($text) + '</pre>'
    $notes = '<description>' + [Security.SecurityElement]::Escape($html) + '</description>'
}
$xml = @"
<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle">
  <channel>
    <title>Usage Monitor for Claude and Codex</title>
    <link>$releases</link>
    <description>Stable Windows releases</description>
    <item>
      <title>Usage Monitor for Claude and Codex $Version</title>
      $notes
      <sparkle:version>$Version.0</sparkle:version>
      <sparkle:shortVersionString>$Version</sparkle:shortVersionString>
      <enclosure url="$releases/download/v$Version/$asset" length="$($installer.Length)"
                 type="application/octet-stream" sparkle:os="windows-x64" sparkle:edSignature="$signature" />
    </item>
  </channel>
</rss>
"@
$null = [xml] $xml
[IO.File]::WriteAllText($output, $xml, [Text.UTF8Encoding]::new($false))
