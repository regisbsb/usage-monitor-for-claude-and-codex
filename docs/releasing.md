# Windows releases

Pushing a stable `vX.Y.Z` tag to `regisbsb/usage-monitor-for-claude-and-codex`
starts the [Windows release workflow](../.github/workflows/release.yml).
After the configured environment approvals and verification steps, the workflow
**publishes automatically** and marks the release as Latest. Branch pushes and
pull requests only run [CI](../.github/workflows/ci.yml).

## Configure the repository once

1. [Enable release immutability](https://docs.github.com/en/code-security/how-tos/secure-your-supply-chain/establish-provenance-and-integrity/prevent-release-changes)
   **before the first release**. GitHub applies this setting to future releases.
   Checking the [repository setting](https://docs.github.com/en/rest/repos/repos#check-if-immutable-releases-are-enabled-for-a-repository)
   requires administration access. The workflow uses the normal job token and
   checks the actual release's immutable flag after publication.
2. Protect `v*` tags against unauthorized creation, changes and deletion. Create
   a GitHub environment named `release`, restrict deployments to release tags
   and configure required reviewers. Review the tagged commit, especially
   workflow and signing changes, before approving a run.
3. Generate one WinSparkle Ed25519 key pair on a trusted Windows machine. In
   PowerShell 7.2 or newer, set `$privateKeyPath` to a new file in a protected
   directory outside the checkout, then run

   ```powershell
   ./scripts/release/prepare-winsparkle.ps1 -ToolOnly
   ./build/winsparkle/winsparkle-tool.exe generate-key --file $privateKeyPath
   ```

   Save the printed public key as the **repository Actions variable**
   `WINSPARKLE_PUBLIC_KEY`. The build needs it before the environment gate.
   Save the exact contents of the generated file as the **release environment
   secret** `WINSPARKLE_PRIVATE_KEY`. Each value is a single base64 string.
   Back up the private key securely and keep it out of the checkout and logs.
   Keep the same pair across releases. Existing installations trust the key
   bundled in their executable and will reject installers signed by a new key.
4. Optionally configure [Windows publisher signing](distribution.md#authenticode).
   WinSparkle signing remains required even when Authenticode is disabled.

The build has read-only repository access. The release job uses `contents: write`
to manage GitHub Releases, `id-token: write` for OIDC and `attestations: write`
for build provenance. Only the installer signing step for WinSparkle receives
the private update key.

## Prepare a stable release

1. Choose a version higher than every published stable version. Use three
   decimal components from 0 through 65535 without leading zeros. Set
   `__version__` in `usage_monitor/__init__.py` to `X.Y.Z` and update the
   numeric and string file and product versions in `version_info.py` to
   `X.Y.Z.0`.
2. Move the release notes from `[Unreleased]` to a new
   `## [X.Y.Z] - YYYY-MM-DD` heading above the older versions in
   [CHANGELOG.md](../CHANGELOG.md). The workflow uses this section for both
   GitHub and WinSparkle.
3. Review the changes and wait for branch CI to pass. A maintainer can then
   push the matching tag on that reviewed commit. Avoid concurrent releases.
   Approve the `release` deployment after checking the build and commit.

The tagged build runs the unit suite, compile and type checks, verifies a
disposable signed feed, exercises the installer handoff with inert executables
and smoke-tests the frozen app with isolated provider state. It checks the
bundled DLL, verifier, key and notices against the staged inputs before
uploading the portable executable and public key. The release job
downloads that artifact by ID from the same run, checks its digest, validates
the version and key, and optionally signs the EXE before building the installer.
It tests the final installer, signs and verifies the installer for WinSparkle,
and attests both executables and the feed.

## Local validation

Run these commands from the repository root in native Windows PowerShell 7.2+
with the project dependencies installed. Use a writable, disposable build
directory if you already run the portable executable from `dist`. The example
uses a local build without a production key. The signing test generates and
removes its own key, verifies a real signature and rejects a same-size change.
The installer test uses an isolated identity and skips the Start menu shortcut.

```powershell
. .\.venv\Scripts\Activate.ps1
python -m unittest discover -s tests
$output = "build/local-$([guid]::NewGuid().ToString('N'))"
python -m PyInstaller --clean --noconfirm --distpath "$output/dist" --workpath "$output/work" usage_monitor.spec
$exe = "$output/dist/UsageMonitorForClaudeAndCodex.exe"
$setup = "$output/dist/UsageMonitorForClaudeAndCodex-Setup.exe"
python scripts/release/smoke.py --exe $exe
$id = [guid]::NewGuid().ToString('N')
./scripts/release/build-installer.ps1 -ExePath $exe -OutputDir "$output/dist" -SmokeId $id
./scripts/release/smoke-installer.ps1 -InstallerPath $setup -ExePath $exe -SmokeId $id
./scripts/release/test-appcast.ps1 -InstallerPath $setup
./scripts/release/test-update-handoff.ps1
```

For a release-style build, set `WINSPARKLE_PUBLIC_KEY`, run
`./scripts/release/prepare-winsparkle.ps1`, and set
`$env:USAGE_MONITOR_WINSPARKLE_DIR = (Resolve-Path build/winsparkle/updates).Path`
before building. Add `--update-assets build/winsparkle/updates` to the frozen
smoke command. No production private key is needed for these checks.

## Build outputs

The [publisher](../scripts/release/publish-release.ps1) uploads five files to a draft.

- `dist/UsageMonitorForClaudeAndCodex.exe`, produced by `python build.py`
- `dist/UsageMonitorForClaudeAndCodex-Setup.exe`, the per-user installer
- `dist/appcast.xml`, pointing at the versioned installer download
- `dist/SHA256SUMS.txt`, covering both executables
- `dist/UsageMonitorForClaudeAndCodex.exe.sha256`, for existing portable users

The checksums and update signature cover the final bytes, including any
Authenticode signatures. The publisher compares every uploaded asset's name,
size, state and SHA-256 with the local files before publishing that draft by ID.
It rechecks the assets and immutability on publication and checks that the
remote tag still points to the tested commit. The stable
[update feed](https://github.com/regisbsb/usage-monitor-for-claude-and-codex/releases/latest/download/appcast.xml)
follows the Latest release.

## Verify and recover

With a current GitHub CLI, verify the immutable release and downloaded files.
Replace the example tag with the published version. Run these commands from
the directory containing the downloads.

```powershell
$repo = 'regisbsb/usage-monitor-for-claude-and-codex'
$tag = 'v1.0.5'
gh release verify $tag --repo $repo
gh release verify-asset $tag UsageMonitorForClaudeAndCodex-Setup.exe --repo $repo
gh attestation verify UsageMonitorForClaudeAndCodex-Setup.exe --repo $repo
Get-FileHash -Algorithm SHA256 -LiteralPath UsageMonitorForClaudeAndCodex.exe, UsageMonitorForClaudeAndCodex-Setup.exe
Get-Content -LiteralPath SHA256SUMS.txt
```

Compare both hashes with the corresponding lines in `SHA256SUMS.txt`. Check
that the stable feed links to the same tag's installer before any optional
[WinGet submission](distribution.md#winget).

- If a run fails before publication, inspect GitHub Releases first. The
  workflow refuses to overwrite an existing draft or release. If a partial
  draft belongs to this failed run, a maintainer can discard just that draft
  and rerun the workflow for the unchanged tag.
- A failed publication request or post-publication check can leave a live
  release. Verify the actual release, tag and assets before retrying. If
  immutability was disabled, enable it for future releases.
- To correct a published build, release a higher version containing the fix
  or reverted code. Never move the original tag or replace a published asset.
