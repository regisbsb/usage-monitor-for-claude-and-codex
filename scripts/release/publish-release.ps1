#Requires -Version 7.2
<# Publish only the verified assets from the protected Windows release job. #>
[CmdletBinding()]
param([Parameter(Mandatory)] [string] $NotesPath)

$ErrorActionPreference = 'Stop'
$repo = 'regisbsb/usage-monitor-for-claude-and-codex'
$tag = $env:GITHUB_REF_NAME
$sha = $env:GITHUB_SHA
if ($env:GITHUB_ACTIONS -cne 'true' -or $env:GITHUB_REPOSITORY -cne $repo -or
    $env:GITHUB_EVENT_NAME -cne 'push' -or $env:GITHUB_REF -cne "refs/tags/$tag" -or
    $tag -cnotmatch '\Av(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}\z' -or
    $tag -cne "v$env:RELEASE_VERSION" -or $sha -cnotmatch '\A[0-9a-f]{40}\z' -or -not $env:GH_TOKEN) {
    throw 'Publication requires the combined repository stable tag workflow.'
}
$version = [version] $env:RELEASE_VERSION
$api = "repos/$repo"

function Assert-ReleaseTag {
    # Resolve an annotated tag to its commit as well as supporting lightweight tags.
    $response = gh api "$api/git/ref/tags/$tag"
    if ($LASTEXITCODE) { throw "Cannot resolve $tag." }
    $target = ($response | ConvertFrom-Json).object
    if ($target.type -ceq 'tag') {
        $response = gh api "$api/git/tags/$($target.sha)"
        if ($LASTEXITCODE) { throw "Cannot resolve annotated tag $tag." }
        $target = ($response | ConvertFrom-Json).object
    }
    if ($target.type -cne 'commit' -or $target.sha -cne $sha) {
        throw "The remote tag $tag does not point at the tested commit."
    }
}

function Assert-ReleaseAssets($Release, [bool] $Draft) {
    if ($Release.id -ne $releaseId -or $Release.tag_name -cne $tag -or $Release.draft -ne $Draft -or
        $Release.prerelease -ne $false -or $Release.assets.Count -ne $assets.Count) {
        throw "Unexpected release or asset set for $tag."
    }
    foreach ($file in $assets) {
        $found = @($Release.assets | Where-Object { $_.name -ceq $file.Name })
        if ($found.Count -ne 1 -or $found[0].state -cne 'uploaded' -or $found[0].size -ne $file.Length -or
            $found[0].digest -cne "sha256:$($hashes[$file.Name])") {
            throw "Upload verification failed for $($file.Name)."
        }
    }
    if (-not $Draft -and $Release.immutable -ne $true) {
        throw "$tag was published without immutability. Check repository release settings immediately."
    }
}

Assert-ReleaseTag
$history = gh api "$api/releases?per_page=100" --paginate --slurp
if ($LASTEXITCODE) { throw 'Cannot check release history.' }
foreach ($page in ($history | ConvertFrom-Json -NoEnumerate)) {
    foreach ($prior in $page) {
        if ($prior.tag_name -ceq $tag) { throw "A draft or release already exists for $tag." }
        if (-not $prior.draft -and -not $prior.prerelease -and $prior.tag_name -cmatch '^v([0-9]+\.[0-9]+\.[0-9]+)$' -and
            [version] $Matches[1] -ge $version) {
            throw "Refusing to replace a newer or equal stable release with $tag."
        }
    }
}

$portable = 'UsageMonitorForClaudeAndCodex.exe'
$installer = 'UsageMonitorForClaudeAndCodex-Setup.exe'
$hashes = @{}
$assets = foreach ($name in $portable, $installer, 'appcast.xml', 'SHA256SUMS.txt', "$portable.sha256") {
    $path = "dist/$name"
    if ($name -ceq 'SHA256SUMS.txt') {
        Set-Content -LiteralPath $path -Encoding ascii -Value @("$($hashes[$portable])  $portable", "$($hashes[$installer])  $installer")
    } elseif ($name -ceq "$portable.sha256") {
        Set-Content -LiteralPath $path -Encoding ascii -Value "$($hashes[$portable])  $portable"
    }
    $file = Get-Item -LiteralPath $path
    if ($file.Name -cne $name -or $file.Length -le 0 -or $file.LinkType) { throw "Invalid release asset $name." }
    $hashes[$name] = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant()
    $file
}

# Keep the numeric ID from creation so a retry cannot publish somebody else's draft.
$response = gh api "$api/releases" --method POST -f "tag_name=$tag" -f "target_commitish=$sha" -F draft=true `
    -f "name=Usage Monitor for Claude and Codex $tag" -F "body=@$NotesPath"
if ($LASTEXITCODE) { throw "Could not create draft $tag." }
$draft = $response | ConvertFrom-Json
$releaseId = $draft.id
if ($releaseId -notmatch '^[1-9][0-9]*$' -or $draft.draft -ne $true -or $draft.tag_name -cne $tag) {
    throw 'Unexpected response while creating a draft.'
}

$paths = $assets.FullName
gh release upload $tag --repo $repo @paths
if ($LASTEXITCODE) { throw "Upload failed for draft $tag." }
$response = gh api "$api/releases/$releaseId"
if ($LASTEXITCODE) { throw "Cannot inspect draft $tag." }
Assert-ReleaseAssets ($response | ConvertFrom-Json) $true
Assert-ReleaseTag
$response = gh api "$api/releases/$releaseId" --method PATCH -F draft=false -f make_latest=true
if ($LASTEXITCODE) { throw "Cannot confirm publication of $tag. Inspect GitHub before retrying." }
Assert-ReleaseAssets ($response | ConvertFrom-Json) $false
Assert-ReleaseTag
Write-Host "Verified https://github.com/$repo/releases/tag/$tag"
