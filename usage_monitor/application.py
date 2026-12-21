"""
Application Supervisor
======================

Coordinates provider monitors and the process-wide pywebview lifecycle.
"""
from __future__ import annotations

import logging
import threading
import traceback
from collections.abc import Callable, Iterable
from typing import Literal

from .app_updates import AppUpdates
from .monitor import ProviderMonitor, crash_log
from .providers.base import Provider
from .settings import CHECK_FOR_APP_UPDATES, STATUS_SERVER_ENABLED, STATUS_SERVER_PORT, ProviderSettings
from .status_server import StatusServer

__all__ = ['AppSupervisor']

log = logging.getLogger(__name__)


class AppSupervisor:
    """Own every tray icon and guarantee process-wide quit and restart."""

    def __init__(self, providers: Iterable[tuple[Provider, ProviderSettings]], notification_identity_registered: bool = False) -> None:
        self.notification_identity_registered = notification_identity_registered
        provider_pairs = list(providers)
        self._stop_event = threading.Event()
        self._request_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._pending_stops: list[tuple[str, Callable[[], None]]] | None = None
        self.restart_requested = False
        self.install_requested = False
        self.app_updates = AppUpdates(self.request_install, automatic=CHECK_FOR_APP_UPDATES)
        self._status_server: StatusServer | None = None
        self.providers = [provider for provider, settings in provider_pairs if settings.enabled]
        enabled_pairs = [(provider, settings) for provider, settings in provider_pairs if settings.enabled]
        self.monitors = [ProviderMonitor(provider, settings, self) for provider, settings in enabled_pairs]

        if not self.monitors:
            raise ValueError('At least one provider must be enabled')

    def request_quit(self) -> None:
        """Request a process-wide stop from either provider icon."""
        self._request_stop('quit')

    def request_restart(self) -> None:
        """Request one process-wide restart after both monitors stop."""
        self._request_stop('restart')

    def request_install(self) -> bool:
        """Accept an installer handoff only if no other exit is in progress."""
        return self._request_stop('install')

    def _request_stop(self, action: Literal['quit', 'restart', 'install']) -> bool:
        # A native updater callback may run while stop() joins updater threads.
        # Never make that callback wait on the lifecycle lock.
        with self._request_lock:
            if self._stop_event.is_set():
                return False
            self.restart_requested = action == 'restart'
            self.install_requested = action == 'install'
            self._stop_event.set()
            return True

    def refresh_menus(self) -> None:
        """Re-render every provider menu after shared process state changes."""
        for monitor in self.monitors:
            try:
                monitor.icon.update_menu()
            except Exception:
                pass

    def run(self) -> None:
        """Start every icon detached and wait until quit or restart is requested."""
        try:
            with self._lifecycle_lock:
                if self._stop_event.is_set():
                    return
                for monitor in self.monitors:
                    monitor.start_detached()
                self._start_status_server()
                try:
                    self.app_updates.start()
                except Exception:
                    log.warning('application update checks unavailable')
            self._stop_event.wait()
        except Exception:
            self.request_quit()
            crash_log(traceback.format_exc())
        finally:
            self.stop()

    def _start_status_server(self) -> None:
        """Start the optional loopback status endpoint if enabled.

        The endpoint is a best-effort convenience for local integrations; a
        bind failure (e.g. the port already in use) is logged and the app
        keeps running without it, never fatally.
        """
        if not STATUS_SERVER_ENABLED:
            return
        server = StatusServer(self.monitors, STATUS_SERVER_PORT)
        try:
            server.start()
        except OSError as exc:
            log.warning('status server disabled (bind failed on port %d): %s', STATUS_SERVER_PORT, exc)
            return
        except Exception:
            log.exception('status server failed to start')
            return
        self._status_server = server

    def stop(self) -> bool:
        """Stop all services, retaining only failed operations for a retry.

        Returns
        -------
        bool
            True only when all cleanup has completed. A replacement process
            or installer must wait until this returns True.
        """
        self.request_quit()
        with self._lifecycle_lock:
            if self._pending_stops is None:
                # Signal both poll loops before waiting on either icon's setup
                # thread. A failure in one service must not skip the others.
                for monitor in self.monitors:
                    monitor.running = False
                self._pending_stops = [(f'{provider.provider_id} cancellation', provider.request_shutdown) for provider in self.providers]
                self._pending_stops.append(('application updater', self.app_updates.stop))
                if self._status_server is not None:
                    self._pending_stops.append(('status server', self._status_server.shutdown))
                for monitor in self.monitors:
                    self._pending_stops.append((f'{monitor.provider.provider_id} icon', monitor.stop))
                for provider in self.providers:
                    self._pending_stops.append((provider.provider_id, provider.shutdown))

            failed: list[tuple[str, Callable[[], None]]] = []
            for name, cleanup in self._pending_stops:
                try:
                    cleanup()
                except Exception as error:
                    log.warning('%s shutdown incomplete (%s)', name, type(error).__name__)
                    failed.append((name, cleanup))
            self._pending_stops = failed
            return not failed
