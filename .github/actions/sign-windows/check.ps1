# Validate before requesting an OIDC token, and again after signing.
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidatePattern('^dist[\\/]UsageMonitorForClaudeAndCodex(?:-Setup)?\.exe\z')]
    [string] $FilePath,
    [switch] $Verify
)

$ErrorActionPreference = 'Stop'
$file = Get-Item -LiteralPath (Join-Path $env:GITHUB_WORKSPACE $FilePath)
if ($file.PSIsContainer -or $file.Length -eq 0 -or $file.FullName -match '[,\r\n]') {
    throw 'Expected a single, non-empty release executable.'
}

$signing = @('ARTIFACT_SIGNING_ENDPOINT', 'ARTIFACT_SIGNING_ACCOUNT', 'ARTIFACT_SIGNING_PROFILE', 'AUTHENTICODE_PUBLISHER')
if (-not $Verify) {
    $enabled = [string] $env:AUTHENTICODE_ENABLED
    if ($enabled -eq 'false') {
        Write-Host 'Authenticode signing explicitly disabled.'
        return
    }
    if ($enabled -eq '' -and -not ($signing | Where-Object { [Environment]::GetEnvironmentVariable($_) })) {
        Write-Host 'Authenticode signing is not configured.'
        return
    }
    if ($enabled -ne 'true') {
        throw 'Set AUTHENTICODE_ENABLED to true or false in the release environment.'
    }
    foreach ($name in $signing + @('AZURE_CLIENT_ID', 'AZURE_TENANT_ID', 'AZURE_SUBSCRIPTION_ID')) {
        if ([string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable($name))) {
            throw "Missing required signing variable $name."
        }
    }
    if ($env:ARTIFACT_SIGNING_ENDPOINT -notmatch '^https://[a-z0-9-]+\.codesigning\.azure\.net/?\z') {
        throw 'Expected a regional Microsoft Artifact Signing HTTPS endpoint.'
    }
    return $file.FullName
}

$signature = Get-AuthenticodeSignature -LiteralPath $file.FullName
if ($signature.Status -ne 'Valid' -or $signature.SignatureType -ne 'Authenticode' -or
    -not $signature.TimeStamperCertificate -or -not $env:AUTHENTICODE_PUBLISHER -or
    $signature.SignerCertificate.Subject -ne $env:AUTHENTICODE_PUBLISHER) {
    throw "The Authenticode signature, timestamp or publisher for $($file.Name) is invalid."
}
