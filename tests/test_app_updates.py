"""Exercise installed, portable and supervised application updates without network access."""
from __future__ import annotations

import base64
import io
import os
import sys
import tempfile
import threading
import unittest
import winreg
from pathlib import Path
from unittest.mock import MagicMock, patch

from usage_monitor import app_updates as updates

__all__: list[str] = []


class TestInstallation(unittest.TestCase):
    def test_source_does_not_consult_installer_registry(self) -> None:
        with patch.object(sys, 'frozen', False, create=True), patch.object(winreg, 'OpenKey') as opened:
            self.assertIsNone(updates._installation())
            opened.assert_not_called()

    def test_only_registered_location_enables_updates(self) -> None:
        directory = Path(r'C:\Example')
        with patch.object(sys, 'frozen', True, create=True), patch.object(winreg, 'OpenKey'), patch.object(winreg, 'QueryValueEx') as query:
            query.return_value = (str(directory), winreg.REG_SZ)
            with patch.object(sys, 'executable', str(directory / 'portable' / updates._EXE)):
                self.assertIsNone(updates._installation())
            with patch.object(sys, 'executable', str(directory / updates._EXE)):
                for value, expected in ((FileNotFoundError(), False), (('1', winreg.REG_SZ), False), ((1, winreg.REG_DWORD), True)):
                    query.side_effect = [(str(directory), winreg.REG_SZ), value]
                    self.assertEqual(updates._installation(), (directory, expected))

    def test_malformed_key_or_untrusted_dll_prevents_loading(self) -> None:
        with tempfile.TemporaryDirectory() as root, patch.object(sys, '_MEIPASS', root, create=True), patch.object(updates.ctypes, 'CDLL') as loader:
            directory = Path(root) / 'updates'
            directory.mkdir()
            (directory / 'WinSparkle.dll').write_bytes(b'unexpected')
            for key in (b'?', b'', base64.b64encode(bytes(32)), base64.b64encode(bytes(range(32)))):
                (directory / 'winsparkle.pub').write_bytes(key)
                with self.assertRaises(ValueError):
                    updates._load_library()
            loader.assert_not_called()


class TestReleaseSignature(unittest.TestCase):
    def setUp(self) -> None:
        self.opener = self.enterContext(patch.object(updates.urllib.request, 'build_opener')).return_value
        self.enterContext(patch.object(updates, '__version__', '1.2.3'))
        self.signature = base64.b64encode(bytes(range(64))).decode()
        self.feed = (
            '<rss xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle"><channel><item>'
            '<sparkle:shortVersionString>1.2.4</sparkle:shortVersionString>'
            '<enclosure url="https://github.com/regisbsb/usage-monitor-for-claude-and-codex/releases/download/'
            f'v1.2.4/{updates._SETUP}" length="42" sparkle:os="windows-x64" sparkle:edSignature="{self.signature}"/>'
            '</item></channel></rss>'
        )

    def test_verification_reads_only_the_fixed_release_feed(self) -> None:
        self.opener.open.return_value = io.BytesIO(self.feed.encode())
        self.assertEqual(updates._release_signature(42), self.signature)
        self.opener.open.assert_called_once_with(updates._FEED.decode(), timeout=5)

    def test_mismatched_metadata_is_rejected(self) -> None:
        for old, new in (('1.2.4', '1.2.3'), ('github.com', 'elsewhere.example'), ('42', '43'),
                         ('windows-x64', 'linux'), (self.signature, ''), ('<rss ', '<!DOCTYPE rss><rss ')):
            with self.subTest(old=old):
                self.opener.open.return_value = io.BytesIO(self.feed.replace(old, new).encode())
                with self.assertRaises(ValueError):
                    updates._release_signature(42)

    def test_redirects_reject_downgrades_and_non_github_hosts(self) -> None:
        for url in ('http://github.com/file', 'https://github.com.example/file', 'https://user@github.com/file'):
            with self.assertRaises(ValueError):
                updates._ReleaseRedirects().redirect_request(None, None, 302, '', {}, url)


class TestAppUpdates(unittest.TestCase):
    def setUp(self) -> None:
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.directory = Path(root.name).resolve()
        self.setup = self.directory / 'Update-01234567-0123-0123-0123-0123456789ab' / updates._SETUP
        self.setup.parent.mkdir()
        self.setup.write_bytes(b'fixture')
        self.enterContext(patch.object(updates, '_temp_directory', return_value=self.directory))
        self.installation = self.enterContext(patch.object(updates, '_installation', return_value=(self.directory, True)))
        self.loader = self.enterContext(patch.object(updates, '_load_library'))
        self.browser = self.enterContext(patch.object(updates.webbrowser, 'open'))
        self.launch = self.enterContext(patch.object(updates.subprocess, 'Popen'))
        self.dll = MagicMock()
        self.loader.return_value = self.dll, b'fixture-key'
        self.verify = self.enterContext(patch.object(updates, '_verify_locked_installer', return_value=True))
        self.dll.win_sparkle_get_automatic_check_for_updates.return_value = 1
        self.request = MagicMock(return_value=True)
        self.updater = updates.AppUpdates(self.request)

    def test_portable_check_is_browser_only(self) -> None:
        self.installation.return_value = None
        self.updater.start()
        self.loader.assert_not_called()
        self.browser.assert_not_called()
        self.updater.check()
        self.browser.assert_called_once_with(updates._RELEASES)
        self.assertEqual(self.updater._on_install(str(self.setup)), -1)
        self.request.assert_not_called()

    def test_invalid_key_falls_back_to_manual_browser_only(self) -> None:
        self.loader.side_effect = ValueError('invalid')
        self.updater.start()
        self.updater.check()
        self.browser.assert_called_once_with(updates._RELEASES)
        self.dll.win_sparkle_init.assert_not_called()

    def test_setting_overrides_installer_opt_in(self) -> None:
        self.dll.win_sparkle_get_automatic_check_for_updates.return_value = 0
        updater = updates.AppUpdates(self.request, automatic=False)
        updater.start()
        self.dll.win_sparkle_set_automatic_check_for_updates.assert_called_once_with(0)
        self.dll.win_sparkle_init.assert_called_once()

    def test_mismatched_preference_disables_native_updates(self) -> None:
        self.dll.win_sparkle_get_automatic_check_for_updates.return_value = 0
        self.updater.start()
        self.dll.win_sparkle_init.assert_not_called()

    def test_concurrent_checks_coalesce_across_both_trays(self) -> None:
        self.updater.start()
        self.updater.start()
        self.dll.win_sparkle_init.assert_called_once()
        self.dll.win_sparkle_set_appcast_url.assert_called_once_with(updates._FEED)
        self.dll.win_sparkle_set_update_check_interval.assert_called_once_with(86400)
        self.dll.win_sparkle_set_automatic_check_for_updates.assert_called_once_with(1)
        workers = [threading.Thread(target=self.updater.check) for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(1)
            self.assertFalse(worker.is_alive())
        self.dll.win_sparkle_check_update_with_ui.assert_called_once()
        self.updater._on_dismissed()
        self.updater.check()
        self.assertEqual(self.dll.win_sparkle_check_update_with_ui.call_count, 2)
        self.browser.assert_not_called()

    def test_reject_unexpected_name_location_and_exit_race(self) -> None:
        self.updater.start()
        for path in (self.directory / updates._SETUP, self.setup.with_name('other.exe'), Path(updates._SETUP)):
            if path.is_absolute():
                path.write_bytes(b'unexpected')
            self.assertEqual(self.updater._on_install(str(path)), -1)
        self.request.assert_not_called()
        self.request.return_value = False
        self.assertEqual(self.updater._on_install(str(self.setup)), -1)
        self.setup.unlink()
        self.updater.stop()
        self.assertFalse(self.updater.launch_installer(self.directory, self.directory, False))
        self.launch.assert_not_called()

    def test_installer_is_locked_until_confirmed_cleanup_and_handoff(self) -> None:
        self.updater.start()
        self.assertEqual(self.updater._on_install(str(self.setup)), 1)
        self.assertEqual(self.updater._on_install(str(self.setup)), -1)
        self.request.assert_called_once()
        with self.assertRaises(PermissionError):
            self.setup.write_bytes(b'replacement')
        self.assertFalse(self.updater.launch_installer(self.directory, self.directory, False))
        self.dll.win_sparkle_cleanup.side_effect = [OSError(), None]
        with self.assertRaises(OSError):
            self.updater.stop()
        self.assertFalse(self.updater.launch_installer(self.directory, self.directory, False))
        self.launch.assert_not_called()
        self.updater.stop()
        self.updater.stop()
        self.assertEqual(self.dll.win_sparkle_cleanup.call_count, 2)
        with patch.dict(os.environ, {'_PYI_APPLICATION_HOME_DIR': 'old'}):
            self.assertTrue(self.updater.launch_installer(self.directory / 'claude', self.directory / 'codex', True))
        self.assertFalse(self.updater.launch_installer(self.directory, self.directory, True))
        self.launch.assert_called_once()
        args = self.launch.call_args
        self.assertEqual(args.args[0], [str(self.setup), '/UPDATE', '/NORESTART', '/SILENT', '/SP-', f'/DIR={self.directory}'])
        env = args.kwargs['env']
        self.assertNotIn('_PYI_APPLICATION_HOME_DIR', env)
        self.assertEqual(env['PYINSTALLER_RESET_ENVIRONMENT'], '1')
        self.assertEqual(env['CLAUDE_CONFIG_DIR'], str(self.directory / 'claude'))
        self.assertEqual(env['CODEX_HOME'], str(self.directory / 'codex'))
        self.assertEqual(env['USAGE_MONITOR_UPDATE_VERBOSE'], '1')
        self.setup.unlink()

    def test_replaced_download_or_unavailable_feed_cannot_request_shutdown(self) -> None:
        self.updater.start()
        self.verify.side_effect = [False, OSError('offline')]
        for _ in range(2):
            self.assertEqual(self.updater._on_install(str(self.setup)), -1)
            self.setup.write_bytes(b'replaced')
        self.request.assert_not_called()
        self.launch.assert_not_called()

    def test_quit_during_verification_blocks_install(self) -> None:
        self.updater.start()
        self.verify.side_effect = lambda *args: self.updater.stop() or True
        self.assertEqual(self.updater._on_install(str(self.setup)), -1)
        self.request.assert_not_called()
        self.setup.unlink()

    def test_unregistered_at_handoff_never_launches(self) -> None:
        self.updater.start()
        self.assertEqual(self.updater._on_install(str(self.setup)), 1)
        self.updater.stop()
        self.installation.return_value = None
        self.assertFalse(self.updater.launch_installer(self.directory, self.directory, False))
        self.launch.assert_not_called()
        self.setup.unlink()
