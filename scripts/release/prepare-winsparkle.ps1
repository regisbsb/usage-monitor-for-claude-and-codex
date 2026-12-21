#Requires -Version 7.2
<#
Stage the verified x64 updater, signature verifier, notices and public key for PyInstaller.
Use -ToolOnly to obtain the companion tool before provisioning the first key.
#>
[CmdletBinding()]
param(
    [switch] $ToolOnly,
    [string] $WorkingDirectory = (Join-Path $PSScriptRoot '../../build/winsparkle')
)

$ErrorActionPreference = 'Stop'
$version = '0.9.4'
$archiveHash = '6037df37fc263bd1650a1c4949681a9d40ffe991d01f35892a406cb5d103c976'
$package = "WinSparkle-$version"
$url = "https://github.com/vslavik/winsparkle/releases/download/v$version/$package.zip"
$root = [IO.Directory]::CreateDirectory($WorkingDirectory).FullName
$archive = Join-Path $root "$package.zip"
$files = @{ 'bin/winsparkle-tool.exe' = 'winsparkle-tool.exe' }
if (-not $ToolOnly) {
    $publicKey = ([string] $env:WINSPARKLE_PUBLIC_KEY).Trim()
    if ($publicKey -cnotmatch '^[A-Za-z0-9+/]{43}=$' -or $publicKey -ceq ('A' * 43 + '=') -or
        [Convert]::ToBase64String([Convert]::FromBase64String($publicKey)) -cne $publicKey) {
        throw 'WINSPARKLE_PUBLIC_KEY must contain a canonical base64 Ed25519 public key.'
    }
    $updates = [IO.Directory]::CreateDirectory((Join-Path $root 'updates')).FullName
    $files['x64/Release/WinSparkle.dll'] = 'updates/WinSparkle.dll'
    $files['COPYING'] = 'updates/COPYING'
    $files['COPYING.expat'] = 'updates/COPYING.expat'
}

if (-not (Test-Path -LiteralPath $archive -PathType Leaf)) {
    Invoke-WebRequest -Uri $url -OutFile $archive -MaximumRetryCount 2
}
if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $archiveHash) {
    throw "Unexpected WinSparkle archive digest. Check or remove $archive before retrying."
}

$zip = [IO.Compression.ZipFile]::OpenRead($archive)
try {
    foreach ($file in $files.GetEnumerator()) {
        $entry = $zip.GetEntry("$package/$($file.Key)")
        if (-not $entry) { throw "Missing WinSparkle component $($file.Key)." }
        [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, (Join-Path $root $file.Value), $true)
    }
} finally {
    $zip.Dispose()
}
if (-not $ToolOnly) {
    Copy-Item -LiteralPath (Join-Path $root 'winsparkle-tool.exe') -Destination $updates -Force
    [IO.File]::WriteAllText((Join-Path $updates 'winsparkle.pub'), $publicKey, [Text.Encoding]::ASCII)
}
