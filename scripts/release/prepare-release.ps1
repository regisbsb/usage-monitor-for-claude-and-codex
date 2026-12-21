#Requires -Version 7.2
<# Validate the tagged source and the Windows version resources in the actual CI output. #>
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $Tag,
    [Parameter(Mandatory)] [string] $NotesPath,
    [string] $ExePath = 'dist/UsageMonitorForClaudeAndCodex.exe'
)

$ErrorActionPreference = 'Stop'
if ($Tag -cnotmatch '\Av(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}\z') {
    throw 'Expected a stable release tag vX.Y.Z without leading zeros.'
}
$version = $Tag.Substring(1)
if ($version.Split('.') | Where-Object { [int] $_ -gt 65535 }) {
    throw 'The version exceeds the Windows version field range.'
}
$source = Get-Content -LiteralPath 'usage_monitor/__init__.py' -Raw
$versions = [regex]::Matches($source, "(?m)^__version__\s*=\s*'([^']+)'\s*$")
if ($versions.Count -ne 1 -or $versions[0].Groups[1].Value -cne $version) {
    throw "Tag $Tag does not match the package version."
}

$exe = Get-Item -LiteralPath $ExePath
$info = $exe.VersionInfo
if ($exe.Name -cne 'UsageMonitorForClaudeAndCodex.exe' -or $info.OriginalFilename -cne $exe.Name -or
    $info.ProductName -cne 'Usage Monitor for Claude and Codex' -or
    $info.FileVersion -cne "$version.0" -or $info.ProductVersion -cne "$version.0" -or
    $info.FileVersionRaw -ne [version] "$version.0" -or $info.ProductVersionRaw -ne [version] "$version.0") {
    throw "The portable executable's Windows identity or version does not match $Tag."
}

$changelog = Get-Content -LiteralPath 'CHANGELOG.md' -Raw
$sections = [regex]::Matches($changelog, '(?ms)^## \[([0-9.]+)\] - (\d{4}-\d{2}-\d{2})\r?\n(.*?)(?=^## |\z)')
if (-not $sections.Count -or $sections[0].Groups[1].Value -cne $version -or
    @($sections | Where-Object { $_.Groups[1].Value -ceq $version }).Count -ne 1) {
    throw "Expected exactly one dated CHANGELOG.md section for $version, above any earlier releases."
}
$null = [datetime]::ParseExact($sections[0].Groups[2].Value, 'yyyy-MM-dd', [cultureinfo]::InvariantCulture)
$notes = $sections[0].Groups[3].Value.Trim()
if (-not $notes) { throw "No release notes for $Tag." }
$baseUrl = "https://github.com/regisbsb/usage-monitor-for-claude-and-codex/blob/$Tag/"
$notes = $notes.Replace('](docs/', "]($baseUrl" + 'docs/')
Set-Content -LiteralPath $NotesPath -Value $notes -Encoding utf8NoBOM
