# Updates and Recovery

## Combined application

Choose **Check for updates…** from either tray icon. The two menus share one updater. Portable copies and source builds open [GitHub Releases](https://github.com/regisbsb/usage-monitor-for-claude-and-codex/releases/latest) in your browser and never schedule checks.

The per-user installer places the executable in `%LOCALAPPDATA%\Programs\UsageMonitorForClaudeAndCodex` by default and adds a Start menu shortcut. Daily checks are opt-in. You can override the installer choice with the shared [`check_for_app_updates` setting](configuration.md). This setting is independent of both provider CLIs.

Installed release builds use WinSparkle to check the [stable GitHub feed](https://github.com/regisbsb/usage-monitor-for-claude-and-codex/releases/latest/download/appcast.xml). WinSparkle verifies the downloaded installer against the Ed25519 public key bundled in the running executable. If the updater or key is missing or invalid, manual checks open the browser and automatic checks stay off.

After you approve installation, the app locks the download against writes and replacement, reads the stable feed again and verifies the file with the bundled WinSparkle verifier. If the network is unavailable, a newer release has superseded the download, or verification fails, the app stays open. Run the check again to retry.

The supervisor then stops both tray icons and providers. Incomplete cleanup blocks the installer. Setup waits up to 15 seconds for the existing executable to become writable, refuses an older or equal automatic update and restarts the installed copy with the same provider directories and verbosity. If the file is still in use, quit other instances using that installation and run the new Setup manually. A manual reinstall can repair the same version. Setup and uninstall leave your settings and logs in place.

### Moving from a portable copy

Disable **Start with Windows** in the portable copy and quit it. Install using Setup in a separate folder. If you kept `usage-monitor-settings.json` beside the portable executable, copy it and any relative event scripts to the installation folder before first launch, or use the shared home settings location. Re-enable autostart from the installed copy if desired. Existing home settings remain available.

## Claude authentication recovery

The Claude provider normally performs only fixed HTTPS usage/profile requests. After a 401, it may invoke the installed native Windows CLI using the fixed command:

```text
claude update
```

Claude Code owns any network access, installation change, or credential renewal performed by that command. The monitor re-reads the selected Claude `.credentials.json` and retries according to the Claude recovery guard.

This command is not a periodic general updater. It runs only as part of Claude authentication recovery. Custom display-only `cli_command` entries are never substituted into this path.

## Codex CLI updates

The Codex provider can periodically invoke the installed native CLI using the fixed command:

```text
codex update
```

This is enabled by `providers.codex.auto_update_codex_cli` and governed by `codex_update_interval`. Before invoking it, the application stops the local app-server child and serializes the update against Codex provider operations. If the child's exit cannot be confirmed, the updater is deferred without consuming the maintenance interval. The next successful Codex read uses a fresh child.

`codex update` can access the network and replace Codex installation files under the current user's permissions. Disable it when Codex is managed by an administrator or package manager:

```json
{
  "providers": {
    "codex": {
      "auto_update_codex_cli": false
    }
  }
}
```

Raw updater stdout and stderr are not logged. The app reports only sanitized outcome metadata and notifies only when the installed version actually changes and `notify_codex_update` is enabled.
