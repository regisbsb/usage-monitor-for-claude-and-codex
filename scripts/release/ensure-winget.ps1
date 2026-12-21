#Requires -Version 5.1
# Use Windows PowerShell for the native Appx cmdlets on the disposable runner.
$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -cne 'true' -or $env:RUNNER_ENVIRONMENT -cne 'github-hosted' -or $env:RUNNER_OS -cne 'Windows') {
    throw 'WinGet provisioning is only for hosted Windows runners.'
}

$apps = Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps'
$env:Path = "$apps;$env:Path"
function Test-WinGetClient {
    if (-not (Get-Command winget.exe -ErrorAction SilentlyContinue)) { return $false }
    $version = winget.exe --version
    return $LASTEXITCODE -eq 0 -and $version -cmatch '^v([0-9.]+)$' -and [version] $Matches[1] -ge [version] '1.28.0'
}

if (-not (Test-WinGetClient)) {
    $base = 'https://github.com/microsoft/winget-cli/releases/download/v1.30.320'
    $files = @{
        'DesktopAppInstaller_Dependencies.zip' = '30201a7a84d2204ec2f22729794f86f726cde5c6f33437d1e54a2bc113b500a0'
        'Microsoft.DesktopAppInstaller_8wekyb3d8bbwe.msixbundle' = 'b2e5161a4e767b18965712a709ddb1b9c01e277a315deb0e125637fa2e627a3c'
    }
    $root = Join-Path $env:RUNNER_TEMP 'winget-client'
    New-Item -ItemType Directory -Path $root | Out-Null
    foreach ($file in $files.Keys) {
        $path = Join-Path $root $file
        curl.exe --fail --silent --show-error --location --proto '=https' --proto-redir '=https' --retry 2 --output $path "$base/$file"
        if ($LASTEXITCODE -ne 0 -or (Get-FileHash -LiteralPath $path).Hash -ne $files[$file]) { throw "Cannot verify $file." }
    }
    Expand-Archive -LiteralPath "$root/DesktopAppInstaller_Dependencies.zip" -DestinationPath "$root/deps"
    $dependencies = (Get-ChildItem -LiteralPath "$root/deps/x64" -Filter '*.appx').FullName
    Add-AppxPackage -Path "$root/Microsoft.DesktopAppInstaller_8wekyb3d8bbwe.msixbundle" -DependencyPath $dependencies
    if (-not (Test-WinGetClient)) { throw 'WinGet 1.28 or newer is required.' }
}
Add-Content -LiteralPath $env:GITHUB_PATH -Value $apps -Encoding utf8
winget.exe --version
