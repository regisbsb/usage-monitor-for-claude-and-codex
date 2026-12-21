#Requires -Version 7.2
<# Supply the WebView2 runtime for frozen smoke on a disposable Windows x64 runner. #>
$ErrorActionPreference = 'Stop'
$runtime = 'Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
foreach ($root in 'HKLM:\Software\WOW6432Node', 'HKCU:\Software') {
    $version = Get-ItemPropertyValue -LiteralPath "$root\$runtime" -Name pv -ErrorAction SilentlyContinue
    if ($version -and [version] $version -gt [version] '0.0.0.0') { return }
}
if ($env:RUNNER_ENVIRONMENT -ne 'github-hosted') { throw 'Install Microsoft Edge WebView2 before running the smoke test.' }
$bootstrapper = Join-Path $env:RUNNER_TEMP 'MicrosoftEdgeWebView2Setup.exe'
Invoke-WebRequest -Uri 'https://go.microsoft.com/fwlink/p/?LinkId=2124703' -OutFile $bootstrapper -MaximumRetryCount 2
$signature = Get-AuthenticodeSignature -LiteralPath $bootstrapper
if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.GetNameInfo('SimpleName', $false) -cne 'Microsoft Corporation') {
    throw 'The WebView2 installer has an unexpected signature.'
}
$process = Start-Process -FilePath $bootstrapper -WindowStyle Hidden -ArgumentList '/silent', '/install' -PassThru -Wait
if ($process.ExitCode) { throw "WebView2 setup failed ($($process.ExitCode))." }
