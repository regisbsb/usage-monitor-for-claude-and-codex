# Generate and validate manifests for one published, immutable release. Submission is opt-in.
#Requires -Version 7.2
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidatePattern('\A(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}\z')]
    [string] $Version,
    [string] $OutputDir = (Join-Path $PSScriptRoot '../../build/winget'),
    [switch] $Submit
)

$ErrorActionPreference = 'Stop'
if ($Version.Split('.') | Where-Object { [int] $_ -gt 65535 }) { throw 'Invalid Windows version.' }
$repo = 'regisbsb/usage-monitor-for-claude-and-codex'
$url = "https://github.com/$repo"
$tag = "v$Version"
$name = 'UsageMonitorForClaudeAndCodex-Setup.exe'
$installerUrl = "$url/releases/download/$tag/$name"
$id = 'regisbsb.UsageMonitorForClaudeAndCodex'
$productCode = 'UsageMonitorForClaudeAndCodex_is1'
$schema = '1.28.0'

$metadata = gh release view $tag --repo $repo --json tagName,isDraft,isPrerelease,isImmutable,assets
if ($LASTEXITCODE -ne 0) { throw "Cannot read release $tag." }
$release = $metadata | ConvertFrom-Json
if ($release.tagName -cne $tag -or $release.isDraft -ne $false -or $release.isPrerelease -ne $false -or $release.isImmutable -ne $true) {
    throw 'WinGet requires a published, immutable stable release of the combined application.'
}
$assets = @($release.assets | Where-Object { $_.name -ceq $name })
if ($assets.Count -ne 1 -or $assets[0].url -cne $installerUrl -or $assets[0].state -ne 'uploaded' -or $assets[0].size -le 0) {
    throw "Missing or unexpected installer asset for $tag."
}

$download = New-Item -ItemType Directory -Path (Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString()))
$installer = Join-Path $download.FullName $name
try {
    gh release download $tag --repo $repo --pattern $name --dir $download.FullName
    if ($LASTEXITCODE -ne 0) { throw "Cannot download the $tag installer." }
    $digest = (Get-FileHash -LiteralPath $installer -Algorithm SHA256).Hash
    $file = Get-Item -LiteralPath $installer
    if ($assets[0].digest -ne "sha256:$digest" -or $assets[0].size -ne $file.Length) { throw 'Installer differs from GitHub release metadata.' }
    gh release verify-asset $tag $installer --repo $repo
    if ($LASTEXITCODE -ne 0) { throw 'GitHub release attestation verification failed.' }
    if ($file.VersionInfo.FileVersionRaw -ne [version] "$Version.0" -or $file.VersionInfo.ProductVersionRaw -ne [version] "$Version.0") {
        throw "Windows installer version does not match $tag."
    }
}
finally {
    if (Test-Path -LiteralPath $installer -PathType Leaf) { Remove-Item -LiteralPath $installer }
    Remove-Item -LiteralPath $download.FullName
}

$directory = Join-Path $OutputDir "manifests/r/regisbsb/UsageMonitorForClaudeAndCodex/$Version"
$directory = (New-Item -ItemType Directory -Path $directory -Force).FullName
$files = @("$id.yaml", "$id.installer.yaml", "$id.locale.en-US.yaml")
if (Get-ChildItem -LiteralPath $directory -Force | Where-Object { $_.Name -notin $files -or $_.PSIsContainer -or $_.LinkType }) {
    throw 'Unexpected files in manifest directory. Use a clean output folder.'
}

@"
# yaml-language-server: `$schema=https://aka.ms/winget-manifest.version.$schema.schema.json

PackageIdentifier: $id
PackageVersion: $Version
DefaultLocale: en-US
ManifestType: version
ManifestVersion: $schema
"@ | Set-Content -LiteralPath (Join-Path $directory "$id.yaml") -Encoding utf8

@"
# yaml-language-server: `$schema=https://aka.ms/winget-manifest.installer.$schema.schema.json

PackageIdentifier: $id
PackageVersion: $Version
InstallerType: inno
Scope: user
UpgradeBehavior: install
ProductCode: $productCode
AppsAndFeaturesEntries:
- DisplayName: Usage Monitor for Claude and Codex
  Publisher: Usage Monitor contributors
  ProductCode: $productCode
Installers:
- Architecture: x64
  InstallerUrl: $installerUrl
  InstallerSha256: $digest
ManifestType: installer
ManifestVersion: $schema
"@ | Set-Content -LiteralPath (Join-Path $directory "$id.installer.yaml") -Encoding utf8

@"
# yaml-language-server: `$schema=https://aka.ms/winget-manifest.defaultLocale.$schema.schema.json

PackageIdentifier: $id
PackageVersion: $Version
PackageLocale: en-US
Publisher: Usage Monitor contributors
PublisherUrl: $url
PublisherSupportUrl: $url/issues
PackageName: Usage Monitor for Claude and Codex
PackageUrl: $url
License: MIT
LicenseUrl: $url/blob/$tag/LICENSE
PrivacyUrl: $url/blob/$tag/PRIVACY.md
ShortDescription: Monitor Claude and Codex usage with two independent Windows system tray icons.
ReleaseNotesUrl: $url/releases/tag/$tag
ManifestType: defaultLocale
ManifestVersion: $schema
"@ | Set-Content -LiteralPath (Join-Path $directory "$id.locale.en-US.yaml") -Encoding utf8

winget validate --manifest $directory --disable-interactivity
if ($LASTEXITCODE -ne 0) { throw 'WinGet manifest validation failed.' }
Write-Host "Validated manifests in $directory"
if ($Submit) {
    wingetcreate submit $directory
    if ($LASTEXITCODE -ne 0) { throw 'WinGet manifest submission failed.' }
}
