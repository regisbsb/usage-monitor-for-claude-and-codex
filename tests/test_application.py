"""Tests for process-wide dual-provider lifecycle coordination."""
from __future__ import annotations

import os
import sys
import threading
import unittest
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import MagicMock, patch

from usage_monitor import __main__ as entry
from usage_monitor.application import AppSupervisor
from usage_monitor.monitor import ProviderMonitor
from usage_monitor.providers.codex.app_server import TransportError


@dataclass
class _Settings:
    enabled: bool = True


class _Provider:
    def __init__(self, provider_id: str, *, fail_start: bool = False) -> None:
        self.provider_id = provider_id
        self.fail_start = fail_start
        self.shutdown_calls = 0

    def request_shutdown(self) -> None:
        pass

    def shutdown(self) -> None:
        self.shutdown_calls += 1


class _Monitor:
    def __init__(self, provider: _Provider, settings: _Settings, supervisor: AppSupervisor) -> None:
        del settings
        self.provider = provider
        self.supervisor = supervisor
        self.running = True
        self.started = threading.Event()
        self.stop_calls = 0
        self.icon = MagicMock()

    def start_detached(self) -> None:
        if self.provider.fail_start:
            raise RuntimeError('icon start failed')
        self.started.set()

    def stop(self) -> None:
        self.stop_calls += 1
        self.running = False


class TestAppSupervisor(unittest.TestCase):
    @patch('usage_monitor.application.ProviderMonitor', _Monitor)
    def test_signals_both_providers_before_joining_any_tray(self) -> None:
        providers = [_Provider('claude'), _Provider('codex')]
        supervisor = AppSupervisor((provider, _Settings()) for provider in providers)
        events = []
        with patch.object(providers[0], 'request_shutdown', side_effect=lambda: events.append('claude')), \
             patch.object(providers[1], 'request_shutdown', side_effect=lambda: events.append('codex')), \
             patch.object(supervisor.monitors[0], 'stop', side_effect=lambda: events.append('join')):
            self.assertTrue(supervisor.stop())
        self.assertEqual(events, ['claude', 'codex', 'join'])

    def test_stop_requires_message_pump_and_poll_thread_exit(self) -> None:
        monitor = ProviderMonitor.__new__(ProviderMonitor)
        monitor.icon = MagicMock()
        monitor._icon_ready = threading.Event()
        monitor._icon_thread = MagicMock()
        monitor._poll_thread = MagicMock()
        with patch('usage_monitor.monitor._ICON_TIMEOUT', 0):
            with self.assertRaisesRegex(TimeoutError, 'starting'):
                monitor.stop()
            monitor.icon.stop.assert_not_called()
            monitor._icon_ready.set()
            with self.assertRaisesRegex(TimeoutError, 'pump'):
                monitor.stop()
            monitor._icon_thread.is_alive.return_value = False
            with self.assertRaisesRegex(TimeoutError, 'polling'):
                monitor.stop()
            monitor._poll_thread.is_alive.return_value = False
            monitor.stop()
            self.assertFalse(monitor.running)

    @patch('usage_monitor.application.ProviderMonitor', _Monitor)
    def test_quit_stops_both_icons_and_providers(self) -> None:
        claude = _Provider('claude')
        codex = _Provider('codex')
        supervisor = AppSupervisor([(claude, _Settings()), (codex, _Settings())])
        thread = threading.Thread(target=supervisor.run)
        thread.start()
        self.assertTrue(all(monitor.started.wait(1) for monitor in supervisor.monitors))

        supervisor.monitors[0].supervisor.request_quit()
        thread.join(2)

        self.assertFalse(thread.is_alive())
        self.assertEqual([monitor.stop_calls for monitor in supervisor.monitors], [1, 1])
        self.assertEqual([claude.shutdown_calls, codex.shutdown_calls], [1, 1])

    @patch('usage_monitor.application.ProviderMonitor', _Monitor)
    def test_restart_is_process_wide_and_idempotent(self) -> None:
        providers = [_Provider('claude'), _Provider('codex')]
        supervisor = AppSupervisor((provider, _Settings()) for provider in providers)
        thread = threading.Thread(target=supervisor.run)
        thread.start()
        self.assertTrue(all(monitor.started.wait(1) for monitor in supervisor.monitors))

        supervisor.request_restart()
        supervisor.request_restart()
        thread.join(2)
        supervisor.stop()

        self.assertTrue(supervisor.restart_requested)
        self.assertEqual([monitor.stop_calls for monitor in supervisor.monitors], [1, 1])
        self.assertEqual([provider.shutdown_calls for provider in providers], [1, 1])

    @patch('usage_monitor.application.ProviderMonitor', _Monitor)
    def test_shutdown_retries_only_the_unconfirmed_provider(self) -> None:
        providers = [_Provider('claude'), _Provider('codex')]
        supervisor = AppSupervisor((provider, _Settings()) for provider in providers)
        supervisor.request_restart()
        with patch.object(providers[1], 'shutdown', side_effect=[TransportError('private detail'), None]) as shutdown, \
             patch.object(supervisor.app_updates, 'stop') as stop_updates:
            with self.assertLogs('usage_monitor.application', level='WARNING') as messages:
                self.assertFalse(supervisor.stop())
            self.assertNotIn('private detail', str(messages.output))
            self.assertTrue(supervisor.stop())
            self.assertTrue(supervisor.stop())
            self.assertEqual(shutdown.call_count, 2)
            stop_updates.assert_called_once_with()
        self.assertEqual(providers[0].shutdown_calls, 1)
        self.assertEqual([monitor.stop_calls for monitor in supervisor.monitors], [1, 1])

    @patch('usage_monitor.application.ProviderMonitor', _Monitor)
    def test_failure_in_one_icon_or_updater_still_stops_both_providers(self) -> None:
        providers = [_Provider('claude'), _Provider('codex')]
        supervisor = AppSupervisor((provider, _Settings()) for provider in providers)
        self.assertTrue(supervisor.request_install())
        with patch.object(supervisor.monitors[0], 'stop', side_effect=RuntimeError('icon still active')), \
             patch.object(supervisor.app_updates, 'stop', side_effect=TimeoutError()), \
             self.assertLogs('usage_monitor.application', level='WARNING'):
            self.assertFalse(supervisor.stop())
        self.assertFalse(any(monitor.running for monitor in supervisor.monitors))
        self.assertEqual(supervisor.monitors[1].stop_calls, 1)
        self.assertEqual([provider.shutdown_calls for provider in providers], [1, 1])

    @patch('usage_monitor.application.ProviderMonitor', _Monitor)
    def test_first_exit_request_wins_and_updater_cleanup_does_not_deadlock_callbacks(self) -> None:
        for action in ('quit', 'restart', 'install'):
            with self.subTest(action=action):
                supervisor = AppSupervisor([(_Provider('claude'), _Settings())])
                if action == 'quit':
                    supervisor.request_quit()
                elif action == 'restart':
                    supervisor.request_restart()
                else:
                    self.assertTrue(supervisor.request_install())
                supervisor.request_restart()
                accepted: list[bool] = []

                def stop_updates() -> None:
                    callback = threading.Thread(target=lambda: accepted.append(supervisor.request_install()), daemon=True)
                    callback.start()
                    callback.join(timeout=1)
                    if callback.is_alive():
                        raise TimeoutError('native updater callback blocked on supervisor cleanup')

                with patch.object(supervisor.app_updates, 'stop', side_effect=stop_updates):
                    self.assertTrue(supervisor.stop())
                self.assertEqual(accepted, [False])
                self.assertEqual(supervisor.restart_requested, action == 'restart')
                self.assertEqual(supervisor.install_requested, action == 'install')

    @patch('usage_monitor.application.crash_log')
    @patch('usage_monitor.application.ProviderMonitor', _Monitor)
    def test_partial_icon_start_failure_cleans_up_every_provider(self, crash_log) -> None:
        providers = [_Provider('claude'), _Provider('codex', fail_start=True)]
        supervisor = AppSupervisor([(provider, _Settings()) for provider in providers])

        supervisor.run()

        crash_log.assert_called_once()
        self.assertEqual([monitor.stop_calls for monitor in supervisor.monitors], [1, 1])
        self.assertEqual([provider.shutdown_calls for provider in providers], [1, 1])

    @patch('usage_monitor.application.ProviderMonitor', _Monitor)
    def test_disabled_provider_is_not_constructed(self) -> None:
        claude = _Provider('claude')
        codex = _Provider('codex')
        supervisor = AppSupervisor([(claude, _Settings()), (codex, _Settings(enabled=False))])

        self.assertEqual([monitor.provider.provider_id for monitor in supervisor.monitors], ['claude'])
        self.assertEqual(supervisor.providers, [claude])


    @patch('usage_monitor.application.ProviderMonitor', _Monitor)
    def test_refresh_menus_updates_both_provider_icons(self) -> None:
        providers = [_Provider('claude'), _Provider('codex')]
        supervisor = AppSupervisor((provider, _Settings()) for provider in providers)

        supervisor.refresh_menus()

        for monitor in supervisor.monitors:
            monitor.icon.update_menu.assert_called_once_with()

    @patch('usage_monitor.application.ProviderMonitor', _Monitor)
    def test_refresh_menus_continues_when_one_icon_fails(self) -> None:
        providers = [_Provider('claude'), _Provider('codex')]
        supervisor = AppSupervisor((provider, _Settings()) for provider in providers)
        supervisor.monitors[0].icon.update_menu.side_effect = RuntimeError('menu unavailable')

        supervisor.refresh_menus()

        supervisor.monitors[1].icon.update_menu.assert_called_once_with()


class TestProcessHandoff(unittest.TestCase):
    def setUp(self) -> None:
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ))
        stack.enter_context(patch.object(sys, 'argv', ['usage-monitor']))
        self.dirs = (Path('selected claude'), Path('selected codex'))
        directories = {'--claude-config-dir': self.dirs[0], '--codex-home': self.dirs[1]}
        stack.enter_context(patch.object(entry, '_selected_directory', side_effect=lambda value, default, flag: directories[flag]))
        stack.enter_context(patch('usage_monitor.dpi.set_process_dpi_awareness'))
        stack.enter_context(patch('usage_monitor.logging_setup.configure_logging'))
        stack.enter_context(patch('usage_monitor.notification_identity.register_notification_identity'))
        stack.enter_context(patch('usage_monitor.single_instance.ensure_single_instance', return_value=True))
        stack.enter_context(patch('usage_monitor.providers.ClaudeProvider'))
        stack.enter_context(patch('usage_monitor.providers.CodexProvider'))
        stack.enter_context(patch('webview.create_window'))
        stack.enter_context(patch('webview.start'))
        self.supervisor = stack.enter_context(patch('usage_monitor.application.AppSupervisor')).return_value
        self.restart = stack.enter_context(patch.object(entry, '_restart_process'))
        self.release = stack.enter_context(patch('usage_monitor.single_instance.release_instance_lock'))
        self.install = self.supervisor.app_updates.launch_installer

    def test_incomplete_cleanup_blocks_restart_and_installer(self) -> None:
        self.supervisor.stop.return_value = False
        for install in (True, False):
            with self.subTest(install=install):
                self.supervisor.install_requested = install
                self.supervisor.restart_requested = not install
                self.assertEqual(entry.main(), 1)
                self.restart.assert_not_called()
                self.install.assert_not_called()
        self.release.assert_not_called()

    def test_handoff_follows_confirmed_shutdown_and_instance_release(self) -> None:
        for install in (True, False):
            with self.subTest(install=install):
                events: list[str] = []
                self.supervisor.install_requested = install
                self.supervisor.restart_requested = not install
                self.supervisor.stop.side_effect = lambda: events.append('stop') or True
                self.release.side_effect = lambda: events.append('release')
                self.restart.side_effect = lambda *args: events.append('restart')
                self.install.side_effect = lambda *args: events.append('install') or True
                self.assertEqual(entry.main(), 0)
                self.assertEqual(events, ['stop', 'release', 'install' if install else 'restart'])
                (self.install if install else self.restart).assert_called_once_with(*self.dirs, False)

    def test_installer_launch_failure_is_not_a_normal_restart(self) -> None:
        self.supervisor.install_requested = True
        self.supervisor.restart_requested = False
        self.supervisor.stop.return_value = True
        self.install.return_value = False
        self.assertEqual(entry.main(), 1)
        self.restart.assert_not_called()


if __name__ == '__main__':
    unittest.main()
