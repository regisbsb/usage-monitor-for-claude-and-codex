# Optional Windows distribution channels

The [release workflow](releasing.md) can add Windows publisher signatures to both downloads.
WinGet submission is a separate maintainer action after publication. Neither option changes
how Claude or Codex connects to its provider.

## Authenticode

The [signing action](../.github/actions/sign-windows/action.yml) uses
[Microsoft Artifact Signing](https://github.com/Azure/artifact-signing-action) with
[GitHub OIDC](https://github.com/Azure/artifact-signing-action/blob/main/docs/OIDC.md).
It signs the portable EXE before packaging, then signs the finished installer before
WinSparkle signing and checksum generation. The action checks the embedded signature,
trusted Windows certificate chain, timestamp and exact publisher subject on each file.
WinSparkle has its own update key. Windows code signing does not replace it.

1. Provision a public trust certificate profile in a supported Azure region. Assign the
   Artifact Signing Certificate Profile Signer role on that profile to a dedicated identity.
2. Configure a federated credential on that identity for issuer
   `https://token.actions.githubusercontent.com`, audience `api://AzureADTokenExchange`
   and subject `repo:regisbsb/usage-monitor-for-claude-and-codex:environment:release`.
   Restrict the GitHub `release` environment to protected release tags. The job requests
   a short-lived token. No Azure client secret or certificate private key goes into GitHub.
3. Set the following GitHub Actions **variables** in the `release` environment.

| Variable | Value |
|---|---|
| `AUTHENTICODE_ENABLED` | `true` to sign both files |
| `AUTHENTICODE_PUBLISHER` | Exact full subject from the signing certificate, as shown by `(Get-AuthenticodeSignature <signed-file>).SignerCertificate.Subject` |
| `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID` | IDs for the federated identity and signing subscription |
| `ARTIFACT_SIGNING_ENDPOINT` | Account's regional endpoint, for example `https://eus.codesigning.azure.net/` |
| `ARTIFACT_SIGNING_ACCOUNT` | Artifact Signing account name |
| `ARTIFACT_SIGNING_PROFILE` | Public trust certificate profile name |

Leave the signing variables unset to skip Authenticode, or explicitly set
`AUTHENTICODE_ENABLED=false`. Incomplete signing configuration, a signing failure or
a signature verification failure blocks publication. Without Authenticode, Windows
may display an unknown publisher warning.

## WinGet

Use PowerShell 7.2 or newer on Windows with WinGet and a current GitHub CLI supporting
[`gh release verify-asset`](https://cli.github.com/manual/gh_release_verify-asset).
After publishing a stable [immutable release](https://docs.github.com/en/code-security/concepts/supply-chain-security/immutable-releases),
generate the manifests using the version without the leading `v`. For example, for
a future `v1.0.5` release, run

```powershell
./scripts/release/new-winget-manifest.ps1 -Version 1.0.5
```

The script downloads the versioned combined installer, checks its SHA-256 against the
release metadata, verifies GitHub's release attestation, then runs
[`winget validate`](https://learn.microsoft.com/en-us/windows/package-manager/winget/validate).
Review the three generated YAML files under `build/winget/manifests/r/regisbsb/UsageMonitorForClaudeAndCodex/<version>/`.
The Inno Setup product code and per-user scope let WinGet identify an existing installation
and upgrade it in place. A portable EXE has no installer registration.

To open a public pull request against `microsoft/winget-pkgs`, install
[WinGetCreate](https://github.com/microsoft/winget-create) and explicitly add `-Submit`.
This rechecks the release and regenerates the manifests. WinGetCreate can prompt for
GitHub authorization. Avoid passing a token on the command line.

```powershell
./scripts/release/new-winget-manifest.ps1 -Version 1.0.5 -Submit
```

Repeat for each published version. Once the community repository accepts the package,
users can install or upgrade it with the following commands. Quit running copies before upgrading.

```powershell
winget install --exact --id regisbsb.UsageMonitorForClaudeAndCodex
winget upgrade --exact --id regisbsb.UsageMonitorForClaudeAndCodex
```
