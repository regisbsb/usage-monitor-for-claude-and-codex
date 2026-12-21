"""
Application
=============

Reusable system tray monitor with independent provider polling and state.
"""
from __future__ import annotations

import ctypes
import math
import sys
import threading
import time
import traceback
import webbrowser
from datetime import datetime, timedelta, timezone
from typing import Any

import pystray  # type: ignore[import-untyped]  # no type stubs available

from .autostart import is_autostart_enabled, set_autostart, sync_autostart_path
from .command import run_event_command
from .idle import get_idle_seconds, is_screensaver_running, is_workstation_locked
from .settings import ProviderSettings
from .formatting import elapsed_pct, field_period, format_credits, format_tooltip, is_active_quota, parse_field_name, popup_label, resolve_display_fields
from .i18n import T
from .popup import UsagePopup
from .refresh import RESET_BUFFER, reset_offsets
from .notification_identity import show_notification
from .tray_icon import create_icon_image, create_status_image, fit_tooltip, taskbar_uses_light_theme, watch_theme_change

__all__ = ['ProviderMonitor', 'crash_log']

_COMBINED_PROJECT_URL = 'https://github.com/regisbsb/usage-monitor-for-claude-and-codex'
_ICON_TIMEOUT = 5.0

# Win32 tray mouse messages, delivered by the shell as the WM_NOTIFY lParam.
# pystray natively acts only on WM_LBUTTONUP; WM_LBUTTONDBLCLK drives the
# optional double-click command.
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203


def _future_iso(**kwargs: float) -> str:
    """Return an ISO 8601 timestamp offset from now by the given timedelta kwargs."""
    return (datetime.now(timezone.utc) + timedelta(**kwargs)).isoformat()


def _align_to_reset(interval: int, next_reset: float | None, poll_fast: int = 120) -> tuple[int, bool]:
    """Shift the next poll so the confirming poll lands just after the reset.

    Every returned interval stays at or above ``POLL_FAST`` (the cache
    cooldown), so the reset is caught without polling faster.  The poll before
    the reset is pulled forward to ``POLL_FAST - RESET_BUFFER`` seconds before
    it (the danger-window start); from there the confirming poll lands
    ``RESET_BUFFER`` seconds after the reset.  When the current poll is
    already too close to pull the previous one forward without breaking the
    cooldown, the confirming poll is committed directly.

    Parameters
    ----------
    interval : int
        The normal cadence interval before reset alignment.
    next_reset : float or None
        Seconds until the nearest upcoming reset, or None.

    Returns
    -------
    tuple[int, bool]
        The (possibly adjusted) interval and whether alignment engaged.
    """
    if next_reset is None or next_reset <= 0:
        return interval, False

    danger = poll_fast - RESET_BUFFER          # last window where a poll can no longer be exact
    post = int(next_reset) + RESET_BUFFER      # offset that lands the poll just after the reset

    if next_reset <= danger:
        # Already inside that last window: the confirming poll can only land
        # POLL_FAST after this one (small, unavoidable overshoot).
        return poll_fast, True

    if post <= interval * 1.5:
        # Reset near enough: commit the confirming poll to just after it.
        return post, True

    if next_reset < interval + danger:
        # A normal interval would drop the next poll into that last window,
        # from where the confirming poll would overshoot.  Pull it forward to
        # the window start (POLL_FAST - RESET_BUFFER before the reset); if
        # that is too close to keep POLL_FAST spacing, commit to the
        # confirming poll directly.
        pre = int(next_reset) - danger
        return (pre if pre >= poll_fast else post), True

    return interval, False                     # reset still far - keep the normal cadence


class ProviderMonitor:
    """One independently scheduled provider tray icon and popup."""

    def __init__(self, provider: Any, settings: ProviderSettings, supervisor: Any) -> None:
        """Set up the tray icon with context menu and polling state."""
        self.provider = provider
        self.settings = settings
        self.supervisor = supervisor
        self.running = True
        self._icon_ready = threading.Event()
        self._icon_thread: threading.Thread | None = None
        self._poll_thread: threading.Thread | None = None
        self.cache = provider.create_cache()

        # Last raw API response (may contain 'error') - for icon and polling decisions
        self._last_response: dict[str, Any] = {}

        # Notification state
        self._prev_utilization: dict[str, float] = {}
        self._prev_account_uuid: str | None = None
        self._first_update_done = False
        self._notified_thresholds: dict[str, float] = {}
        self._no_auth_notified = False

        # Adaptive polling state
        self._fast_polls_remaining = 0
        self._auth_error_streak = 0
        self._last_maintenance_check: float | None = None
        # Guarded by _notify_lock: deferrals arrive from the popup and poll
        # threads while the poll loop flushes.
        self._notify_lock = threading.Lock()
        self._deferred_notifications: dict[str, tuple[str, str]] = {}

        # Popup state
        self._popup_lock = threading.Lock()
        self._popup_open = False
        self._popup_closed_at = 0.0
        self._next_poll_time: float | None = None

        # Popup and tray requests share one per-provider manual refresh.  The
        # provider cache continues to own serialization with scheduled polls.
        self._manual_refresh_lock = threading.Lock()
        self._manual_refresh_condition = threading.Condition(self._manual_refresh_lock)
        self._manual_refresh_active = False

        # Theme state
        self._light_taskbar = taskbar_uses_light_theme()

        self.restart_requested = False

        # Non-default config dirs get a tooltip prefix so multiple
        # instances (one per Claude account) can be told apart.
        config_dir = getattr(provider, 'config_dir', None)
        self._tooltip_prefix = f'[{config_dir.name}] ' if config_dir and getattr(provider, 'custom_config', False) else ''

        self.icon = pystray.Icon(
            provider.icon_name,
            icon=create_icon_image(
                0, 0, self._light_taskbar,
                icon_style=settings.icon_style,
                zero_state_glyph=getattr(provider, 'zero_state_glyph', 'C'),
            ),
            title=fit_tooltip(self._tooltip_prefix + T['loading']),
            menu=pystray.Menu(
                pystray.MenuItem(T['menu_show'].replace('Claude', provider.display_name), self.on_show_popup, default=True),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem(
                    T['autostart'], self.on_toggle_autostart,
                    checked=lambda item: is_autostart_enabled(),
                    visible=getattr(sys, 'frozen', False),
                ),
                pystray.MenuItem(T['test_commands'], pystray.Menu(
                    pystray.MenuItem(T['test_reset_5h'], self.on_test_reset_5h, enabled=bool(settings.on_reset_command)),
                    pystray.MenuItem(T['test_reset_7d'], self.on_test_reset_7d, enabled=bool(settings.on_reset_command)),
                    pystray.MenuItem(T['test_threshold_5h'], self.on_test_threshold_5h, enabled=bool(settings.on_threshold_command)),
                    pystray.MenuItem(T['test_threshold_7d'], self.on_test_threshold_7d, enabled=bool(settings.on_threshold_command)),
                    pystray.MenuItem(T['test_startup'], self.on_test_startup, enabled=bool(settings.on_startup_command)),
                    pystray.MenuItem(T['test_double_click'], self.on_test_double_click, enabled=bool(settings.on_double_click_command)),
                ), enabled=bool(
                    settings.on_reset_command or settings.on_startup_command
                    or settings.on_threshold_command or settings.on_double_click_command
                )),
                pystray.MenuItem(T['restart'], self.on_restart),
                pystray.MenuItem(T['refresh'], self.on_refresh),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem(T['check_app_updates'], self.on_check_app_updates),
                pystray.MenuItem(T['menu_project'], pystray.Menu(
                    pystray.MenuItem(T['menu_combined_project'], self.on_open_combined_project),
                    pystray.MenuItem(T['menu_original_project'], self.on_open_original_project),
                )),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem(T['quit'], self.on_quit),
            ),
        )

        # Double-click support.  pystray fires the default action (the popup) on
        # every left-button release, so a double-click command requires deferring
        # that single click by the system double-click interval and cancelling it
        # when a second click arrives.  Only wired up when a command is
        # configured, so the default single-click behavior is otherwise untouched.
        self._click_lock = threading.Lock()
        self._single_click_timer: threading.Timer | None = None
        self._swallow_next_up = False
        if settings.on_double_click_command:
            self._double_click_seconds = ctypes.windll.user32.GetDoubleClickTime() / 1000.0
            self._install_double_click_handler()

    # Menu actions

    def on_show_popup(self, icon: Any = None, item: Any = None) -> None:
        with self._popup_lock:
            if self._popup_open:
                return
            if time.time() - self._popup_closed_at < 0.15:
                return
            self._popup_open = True
        threading.Thread(target=self._open_popup, daemon=True).start()

    def on_toggle_autostart(self, icon: Any = None, item: Any = None) -> None:
        set_autostart(not is_autostart_enabled())
        self.supervisor.refresh_menus()

    def on_restart(self, icon: Any = None, item: Any = None) -> None:
        self.restart_requested = True
        self.supervisor.request_restart()

    def on_refresh(self, icon: Any = None, item: Any = None) -> None:
        """Request this provider's refresh without blocking the tray thread."""
        self.request_refresh()

    def request_refresh(self) -> bool:
        """Start a daemon worker for this provider's manual refresh.

        Returns
        -------
        bool
            True after the worker was started.
        """
        worker = threading.Thread(target=self.refresh_now, daemon=True)
        worker.start()
        return True

    def refresh_now(self) -> bool:
        """Run one manual provider refresh, coalescing concurrent requests.

        Returns
        -------
        bool
            True when a provider result was returned; False when a cooldown,
            another request or shutdown made this refresh unnecessary.
        """
        with self._manual_refresh_condition:
            if not self.running:
                return False
            if self._manual_refresh_active:
                while self._manual_refresh_active:
                    self._manual_refresh_condition.wait()
                return False
            self._manual_refresh_active = True

        try:
            result = self.cache.update(manual=True)
            if result.data is None or not self.running:
                return False
            self._apply_update(result)
            return True
        finally:
            with self._manual_refresh_condition:
                self._manual_refresh_active = False
                self._manual_refresh_condition.notify_all()

    def on_open_combined_project(self, icon: Any = None, item: Any = None) -> None:
        webbrowser.open(_COMBINED_PROJECT_URL)

    def on_check_app_updates(self, icon: Any = None, item: Any = None) -> None:
        """Use the same application updater from either provider menu."""
        self.supervisor.app_updates.check()

    def on_open_original_project(self, icon: Any = None, item: Any = None) -> None:
        webbrowser.open(self.provider.project_url)

    def on_test_reset_5h(self, icon: Any = None, item: Any = None) -> None:
        run_event_command(self.settings.on_reset_command, {
            'USAGE_MONITOR_PROVIDER': self.provider.provider_id,
            'USAGE_MONITOR_EVENT': 'reset',
            'USAGE_MONITOR_VARIANT': 'five_hour',
            'USAGE_MONITOR_UTILIZATION': '0',
            'USAGE_MONITOR_PREV_UTILIZATION': '95',
            'USAGE_MONITOR_UTILIZATION_FIVE_HOUR': '0',
            'USAGE_MONITOR_UTILIZATION_SEVEN_DAY': '45',
            'USAGE_MONITOR_RESETS_AT': _future_iso(hours=5),
            'USAGE_MONITOR_TITLE': self._notification_text('notify_reset_title'),
            'USAGE_MONITOR_MESSAGE': self._notification_text('notify_reset_provider'),
        }, capture_output=True)

    def on_test_reset_7d(self, icon: Any = None, item: Any = None) -> None:
        run_event_command(self.settings.on_reset_command, {
            'USAGE_MONITOR_PROVIDER': self.provider.provider_id,
            'USAGE_MONITOR_EVENT': 'reset',
            'USAGE_MONITOR_VARIANT': 'seven_day',
            'USAGE_MONITOR_UTILIZATION': '0',
            'USAGE_MONITOR_PREV_UTILIZATION': '99',
            'USAGE_MONITOR_UTILIZATION_FIVE_HOUR': '12',
            'USAGE_MONITOR_UTILIZATION_SEVEN_DAY': '0',
            'USAGE_MONITOR_RESETS_AT': _future_iso(days=7),
            'USAGE_MONITOR_TITLE': self._notification_text('notify_reset_title'),
            'USAGE_MONITOR_MESSAGE': self._notification_text('notify_reset_provider'),
        }, capture_output=True)

    def on_test_threshold_5h(self, icon: Any = None, item: Any = None) -> None:
        run_event_command(self.settings.on_threshold_command, {
            'USAGE_MONITOR_PROVIDER': self.provider.provider_id,
            'USAGE_MONITOR_EVENT': 'threshold',
            'USAGE_MONITOR_VARIANT': 'five_hour',
            'USAGE_MONITOR_UTILIZATION': '82',
            'USAGE_MONITOR_THRESHOLD': '80',
            'USAGE_MONITOR_RESETS_AT': _future_iso(hours=3),
            'USAGE_MONITOR_TITLE': T['notify_threshold_title'],
            'USAGE_MONITOR_MESSAGE': T['notify_threshold_generic'].format(label=popup_label('five_hour'), pct='82'),
        }, capture_output=True)

    def on_test_threshold_7d(self, icon: Any = None, item: Any = None) -> None:
        run_event_command(self.settings.on_threshold_command, {
            'USAGE_MONITOR_PROVIDER': self.provider.provider_id,
            'USAGE_MONITOR_EVENT': 'threshold',
            'USAGE_MONITOR_VARIANT': 'seven_day',
            'USAGE_MONITOR_UTILIZATION': '81',
            'USAGE_MONITOR_THRESHOLD': '80',
            'USAGE_MONITOR_RESETS_AT': _future_iso(days=4),
            'USAGE_MONITOR_TITLE': T['notify_threshold_title'],
            'USAGE_MONITOR_MESSAGE': T['notify_threshold_generic'].format(label=popup_label('seven_day'), pct='81'),
        }, capture_output=True)

    def on_test_startup(self, icon: Any = None, item: Any = None) -> None:
        run_event_command(self.settings.on_startup_command, {
            'USAGE_MONITOR_PROVIDER': self.provider.provider_id,
            'USAGE_MONITOR_EVENT': 'startup',
            'USAGE_MONITOR_UTILIZATION_FIVE_HOUR': '0',
            'USAGE_MONITOR_RESETS_AT_FIVE_HOUR': '',
            'USAGE_MONITOR_UTILIZATION_SEVEN_DAY': '45',
            'USAGE_MONITOR_RESETS_AT_SEVEN_DAY': _future_iso(days=3),
        }, capture_output=True)

    def on_test_double_click(self, icon: Any = None, item: Any = None) -> None:
        run_event_command(self.settings.on_double_click_command, {
            'USAGE_MONITOR_PROVIDER': self.provider.provider_id,
            'USAGE_MONITOR_EVENT': 'double_click',
            'USAGE_MONITOR_UTILIZATION_FIVE_HOUR': '30',
            'USAGE_MONITOR_RESETS_AT_FIVE_HOUR': _future_iso(hours=3),
            'USAGE_MONITOR_UTILIZATION_SEVEN_DAY': '55',
            'USAGE_MONITOR_RESETS_AT_SEVEN_DAY': _future_iso(days=4),
        }, capture_output=True)

    def on_quit(self, icon: Any = None, item: Any = None) -> None:
        self.supervisor.request_quit()

    # Popup

    def _should_refresh_usage(self) -> bool:
        """Return whether opening the popup should trigger a background usage fetch.

        Refreshes stale data, with one exception: when a quota reset is closer
        than the cache cooldown, a fetch now would advance
        ``last_success_time`` into the last ``POLL_FAST`` window before the
        reset and force the reset-aligned poll to overshoot.  Such a fetch is
        deferred to the scheduled reset poll, whose fresh data the open popup
        picks up live.  The very first fetch (no data yet) always refreshes.
        """
        last = self.cache.last_success_time
        if last is None:
            return True
        if time.time() - last < self.settings.poll_fast:
            return False

        next_reset = self._seconds_until_next_reset()
        return not (next_reset is not None and next_reset < self.settings.poll_fast)

    def _open_popup(self) -> None:
        # _popup_open is set True under _popup_lock (in on_show_popup) and
        # reset here without the lock.  This is safe because False is the
        # permissive default - a momentary stale True only delays the next open.
        try:
            needs_profile = not self.cache.profile
            needs_refresh = self._should_refresh_usage()
            if needs_profile or needs_refresh:
                # Single thread: ensure_profile() and update() both acquire
                # cache._lock, so they must run sequentially.  Two threads
                # would cause update()'s non-blocking acquire to fail while
                # ensure_profile() holds the lock.
                def _bg_refresh() -> None:
                    if needs_profile:
                        self.cache.ensure_profile()
                    if needs_refresh:
                        self.update()
                threading.Thread(target=_bg_refresh, daemon=True).start()
            UsagePopup(self)
        finally:
            self._popup_closed_at = time.time()
            self._popup_open = False

    # Double-click handling

    def _install_double_click_handler(self) -> None:
        """Replace pystray's tray-message handler with a double-click-aware one.

        Locates the ``WM_NOTIFY`` entry in pystray's handler table by identity
        and swaps in :meth:`_on_tray_message`, keeping the original handler for
        right-click and every other message.
        """
        self._pystray_on_notify = self.icon._on_notify
        for code, handler in self.icon._message_handlers.items():
            if handler == self._pystray_on_notify:
                self.icon._message_handlers[code] = self._on_tray_message
                break

    def _on_tray_message(self, wparam: int, lparam: int) -> int:
        """Dispatch a tray mouse message, adding double-click handling.

        A left-button release schedules the popup after the double-click
        interval; a double-click cancels that pending popup and runs the
        configured command instead.  The trailing release that follows every
        double-click is swallowed so it does not schedule a second popup.  All
        other messages (right-click menu, etc.) fall through to pystray's own
        handler.
        """
        if lparam == WM_LBUTTONUP:
            with self._click_lock:
                if self._swallow_next_up:
                    self._swallow_next_up = False
                    return 0
                if self._single_click_timer is not None:
                    self._single_click_timer.cancel()
                self._single_click_timer = threading.Timer(self._double_click_seconds, self._fire_single_click)
                self._single_click_timer.daemon = True
                self._single_click_timer.start()
            return 0

        if lparam == WM_LBUTTONDBLCLK:
            with self._click_lock:
                self._swallow_next_up = True
                if self._single_click_timer is not None:
                    self._single_click_timer.cancel()
                    self._single_click_timer = None
            self._run_double_click_command()
            return 0

        return self._pystray_on_notify(wparam, lparam)

    def _fire_single_click(self) -> None:
        """Open the popup once the double-click interval passes without a second click.

        Bails out if the timer was cleared meanwhile - a double-click that
        arrived right as the timer fired cancels it here, so the popup never
        opens for a completed double-click.
        """
        with self._click_lock:
            if self._single_click_timer is None:
                return
            self._single_click_timer = None
        self.on_show_popup()

    # Tray rendering

    def _render_tray(self) -> None:
        """Re-render tray icon and tooltip from current state."""
        data = self._last_response
        if 'error' in data:
            auth_glyph = getattr(self.provider, 'auth_error_glyph', '!')
            self.icon.icon = create_status_image(auth_glyph if data.get('auth_error') else '!', self._light_taskbar)
        else:
            slots = resolve_display_fields(self.settings.icon_fields, data, 2)
            top_slot = slots[0] or ''
            bottom_slot = slots[1] or ''
            top_field, top_mode = top_slot.split(':', 1) if ':' in top_slot else (top_slot, 'utilization')
            bottom_field, bottom_mode = bottom_slot.split(':', 1) if ':' in bottom_slot else (bottom_slot, 'utilization')
            # isinstance instead of truthiness: a configured field may point at
            # a non-dict response value (e.g. the raw limits array).
            top_entry = data.get(top_field)
            bottom_entry = data.get(bottom_field)
            if not isinstance(top_entry, dict):
                top_entry = {}
            if not isinstance(bottom_entry, dict):
                bottom_entry = {}
            pct_top = top_entry.get('utilization', 0) or 0
            pct_bottom = bottom_entry.get('utilization', 0) or 0
            top_period = field_period(top_field)
            bottom_period = field_period(bottom_field)
            schedule = self.settings.work_schedule
            time_pct_top = elapsed_pct(top_entry.get('resets_at', ''), top_period, field=top_field, work_schedule=schedule) if top_period else None
            time_pct_bottom = (
                elapsed_pct(bottom_entry.get('resets_at', ''), bottom_period, field=bottom_field, work_schedule=schedule) if bottom_period else None
            )
            extra = data.get('extra_usage') or {}
            extra_limit = extra.get('monthly_limit') or 0
            extra_used = extra.get('used_credits') or 0
            # A missing/null monthly_limit means uncapped pay-as-you-go extra
            # usage, which cannot be exhausted.
            extra_usage_available = bool(extra.get('is_enabled')) and (extra_limit <= 0 or extra_used < extra_limit)
            self.icon.icon = create_icon_image(
                pct_top, pct_bottom, self._light_taskbar,
                mode_top=top_mode, mode_bottom=bottom_mode,
                time_pct_top=time_pct_top, time_pct_bottom=time_pct_bottom,
                extra_usage_available=extra_usage_available,
                bar_count=sum(slot is not None for slot in slots),
                icon_style=self.settings.icon_style,
                zero_state_glyph=getattr(self.provider, 'zero_state_glyph', 'C'),
            )
        tooltip = format_tooltip(
            data, self.settings.tooltip_fields, f'{self.provider.display_name} Usage',
            getattr(self.provider, 'auth_error_label', None), getattr(self.provider, 'auth_error_short', None),
        )
        self.icon.title = fit_tooltip(self._tooltip_prefix + tooltip)

    def _on_theme_changed(self) -> None:
        """Re-render the tray icon when the Windows theme changes."""
        light = taskbar_uses_light_theme()
        if light == self._light_taskbar:
            return

        self._light_taskbar = light
        if self._last_response:
            self._render_tray()

    # Update orchestration

    def update(self, force: bool = False) -> None:
        """Request a data refresh from the cache and process the result.

        Parameters
        ----------
        force : bool
            When True, bypass the cache cooldown and the 429 rate-limit
            backoff so the refresh happens immediately.  Used after a
            confirmed account switch, where the freshly selected account
            has no polling history that those throttles need to protect.
        """
        self._apply_update(self.cache.update(force=force))

    def _apply_update(self, result: Any) -> None:
        """Update tray and alert state for either kind of cache refresh."""
        if result.data is None:
            return

        self._last_response = result.data
        self._render_tray()

        if result.data.get('no_auth'):
            if not self._no_auth_notified:
                message = getattr(self.provider, 'no_auth_message', T['warn_login'])
                self._notify(message, f'{self.provider.display_name} Usage')
                self._no_auth_notified = True
        else:
            self._no_auth_notified = False

        # Handle CLI update notification from token refresh
        token_refresh = getattr(result, 'token_refresh', None)
        if self.settings.notify_update and token_refresh and token_refresh.updated:
            self._notify(
                self._notification_text('notify_update_provider', old=token_refresh.old_version, new=token_refresh.new_version),
                self._notification_text('notify_update_provider_title'),
            )

        if 'error' in result.data:
            return

        # The credentials token changed after this usage data was fetched: the user switched
        # accounts while the request was in flight, so the data still belongs to the previous
        # account.  Comparing it against the new account's profile would announce the switch on
        # top of the old account's numbers and consume the UUID baseline, leaving the stale data
        # in place until the next regular poll.  Keep every baseline untouched instead - for a
        # real switch the poll loop's token watcher forces an immediate refetch that reports it
        # with the new data; a same-account token rotation just resumes on the next poll.
        result_is_current = getattr(self.provider, 'result_is_current', lambda value: True)
        if not result_is_current(result):
            return

        # Detect account switch: re-fetch profile if the access token changed, then compare UUIDs.
        # When the user runs 'claude auth login', the token changes and the next profile fetch
        # returns a different account UUID, preventing a false quota-reset notification.
        self.cache.ensure_profile()
        current_profile = self.cache.profile
        current_account_uuid = (current_profile.get('account') or {}).get('uuid') if isinstance(current_profile, dict) else None

        # Unknown identity with a known baseline: the profile fetch failed
        # after a token change, so this usage data may already belong to a
        # different account.  Skip all cross-poll comparisons and keep the
        # baselines untouched; the poll where the profile is readable again
        # detects the switch (or resumes normally for the same account).
        if self._prev_account_uuid is not None and current_account_uuid is None:
            return

        if self._prev_account_uuid is not None and current_account_uuid is not None and current_account_uuid != self._prev_account_uuid:
            email = (current_profile.get('account') or {}).get('email', '')
            message = T['notify_account_switched'].format(email=email) if email else T['notify_account_switched_title']
            self._notify_or_defer('account_switched', message, T['notify_account_switched_title'])
            self._prev_utilization = {}
            self._notified_thresholds = {}
            self._prev_account_uuid = current_account_uuid
            return
        self._prev_account_uuid = current_account_uuid

        # Collect all quota fields with utilization (extra_usage has a different structure)
        quota_fields: dict[str, float] = {}
        for key, value in result.data.items():
            if key == 'extra_usage':
                continue
            if is_active_quota(key, value):
                quota_fields[key] = value.get('utilization', 0) or 0

        # Notify when quota resets after being nearly exhausted, but only if no other quota is blocking usage.
        # While idle/locked, defer notifications until the user returns (avoids lock screen privacy concerns).
        # The message carries no field information, so several quotas resetting
        # within one polling gap still produce a single notification.
        reset_detected = False
        for key, pct in quota_fields.items():
            prev = self._prev_utilization.get(key)
            if prev is None:
                continue

            parsed = parse_field_name(key)
            if parsed is None:
                continue

            _, unit, _ = parsed
            reset_threshold = 95 if unit == 'hour' else 98
            any_blocking = any(other_pct >= 99 for other_key, other_pct in quota_fields.items() if other_key != key)

            if prev > reset_threshold and pct < prev and not any_blocking:
                reset_detected = True

        if reset_detected:
            self._notify_or_defer(
                'reset',
                self._notification_text('notify_reset_provider'),
                self._notification_text('notify_reset_title'),
            )

        # Run reset command on any detected usage drop (independent of notification threshold)
        for key, pct in quota_fields.items():
            prev = self._prev_utilization.get(key)
            if prev is not None and pct < prev:
                self._run_reset_command(key, pct, prev, data=result.data, entry=result.data.get(key, {}))

        self._check_threshold_alerts(result.data)

        # Adaptive polling: speed up when icon top field usage is increasing
        resolved_icon_top = resolve_display_fields(self.settings.icon_fields, result.data, 2)[0]
        icon_top_key = resolved_icon_top.split(':', 1)[0] if resolved_icon_top else ''
        icon_top_pct = quota_fields.get(icon_top_key, 0)
        icon_top_prev = self._prev_utilization.get(icon_top_key)
        if icon_top_prev is not None and icon_top_pct > icon_top_prev:
            self._fast_polls_remaining = self.settings.poll_fast_extra + 1
        elif self._fast_polls_remaining > 0:
            self._fast_polls_remaining -= 1

        self._prev_utilization = quota_fields

        if not self._first_update_done:
            self._run_startup_command(result.data)

        self._first_update_done = True

    # Notifications

    def _notification_text(self, key: str, **values: Any) -> str:
        """Format localized notification text for this provider."""
        values.setdefault('provider', self.provider.display_name)
        values.setdefault('cli', getattr(self.provider, 'cli_display_name', self.provider.display_name))
        return T[key].format(**values)

    def _notify(self, message: str, title: str) -> None:
        """Deliver a provider notification under the combined product identity."""
        registered = self.supervisor.notification_identity_registered is True
        show_notification(self.icon, message, title, registered)

    def _notify_or_defer(self, category: str, message: str, title: str) -> None:
        """Show a notification immediately, or defer it if the user is away.

        Parameters
        ----------
        category : str
            Deduplication key (e.g. ``'reset'``, ``'threshold_five_hour'``).
            While deferred, only the latest notification per category is
            kept so the user does not get a flood on return.
        message : str
            Notification body text.
        title : str
            Notification title.
        """
        if self._is_user_away():
            with self._notify_lock:
                self._deferred_notifications[category] = (message, title)
        else:
            self._notify(message, title)

    def _flush_deferred_notifications(self) -> None:
        """Show all deferred notifications and clear the queue.

        The queue is swapped out under the lock so a deferral landing
        mid-flush (from the popup thread) is kept for the next flush
        instead of mutating the dict being iterated.
        """
        with self._notify_lock:
            pending, self._deferred_notifications = self._deferred_notifications, {}
        for message, title in pending.values():
            self._notify(message, title)

    def _check_threshold_alerts(self, data: dict[str, Any]) -> None:
        """Show a notification when usage crosses a configured threshold.

        Dynamically detects all quota fields in the API response.  For
        each field, finds the highest threshold exceeded by current
        utilization.  If it exceeds a threshold not yet notified, shows a
        single notification with the current usage percentage.  When usage
        drops (e.g. after reset), tracking resets so thresholds can
        re-trigger in the next cycle.
        """
        for variant_key, entry in data.items():
            if variant_key == 'extra_usage':
                continue
            if not is_active_quota(variant_key, entry):
                continue

            pct = entry['utilization']
            thresholds = self.settings.alert_thresholds(variant_key)
            if not thresholds:
                continue

            exceeded = [t for t in thresholds if pct >= t]
            highest_exceeded = max(exceeded) if exceeded else 0
            last_notified = self._notified_thresholds.get(variant_key, 0)

            if (
                self.settings.alert_time_aware and highest_exceeded > last_notified
                and highest_exceeded < self.settings.alert_time_aware_below
            ):
                period = field_period(variant_key)
                if period:
                    time_pct = elapsed_pct(entry.get('resets_at') or '', period, field=variant_key, work_schedule=self.settings.work_schedule)
                    if time_pct is not None and pct <= time_pct:
                        self._notified_thresholds[variant_key] = highest_exceeded
                        continue

            if highest_exceeded > last_notified:
                title = T['notify_threshold_title']
                label = popup_label(variant_key)
                message = T['notify_threshold_generic'].format(label=label, pct=f'{pct:.0f}')
                self._notify_or_defer(f'threshold_{variant_key}', message, title)
                self._run_threshold_command(variant_key, pct, highest_exceeded, entry, title, message)
                self._notified_thresholds[variant_key] = highest_exceeded
            elif highest_exceeded < last_notified:
                self._notified_thresholds[variant_key] = highest_exceeded

        self._check_extra_usage_alerts(data)

    def _check_extra_usage_alerts(self, data: dict[str, Any]) -> None:
        """Show a notification when extra usage crosses a configured threshold.

        Extra usage has a different data format (``used_credits`` /
        ``monthly_limit``) and no time-based reset, so it is handled
        separately from the sliding-window quotas.
        """
        extra = data.get('extra_usage')
        if not extra or not extra.get('is_enabled'):
            return

        used = extra.get('used_credits', 0) or 0
        currency = extra.get('currency')
        decimal_places = extra.get('decimal_places')
        used_text = format_credits(used, currency, decimal_places)

        limit = extra.get('monthly_limit', 0) or 0
        if limit > 0:
            pct = used / limit * 100
            thresholds = self.settings.alert_thresholds('extra_usage')
            exceeded = [t for t in thresholds if pct >= t]
            highest_exceeded = max(exceeded) if exceeded else 0
            last_notified = self._notified_thresholds.get('extra_usage', 0)

            if highest_exceeded > last_notified:
                title = T['notify_threshold_title']
                limit_text = format_credits(limit, currency, decimal_places)
                message = T['notify_threshold_extra_usage'].format(
                    pct=f'{pct:.0f}', used=used_text, limit=limit_text,
                )
                self._notify_or_defer('threshold_extra_usage', message, title)
                self._run_threshold_command(
                    'extra_usage', pct, highest_exceeded, extra, title, message,
                    extra_used=used_text, extra_limit=limit_text,
                )
                self._notified_thresholds['extra_usage'] = highest_exceeded
            elif highest_exceeded < last_notified:
                self._notified_thresholds['extra_usage'] = highest_exceeded

        self._check_extra_usage_spent_alerts(extra, used, used_text)

    def _check_extra_usage_spent_alerts(self, extra: dict[str, Any], used: float, used_text: str) -> None:
        """Show a notification when extra-usage spending crosses a configured amount.

        Amounts in ``ALERT_EXTRA_USAGE_SPENT`` are absolute major-unit values
        (e.g. dollars), so they also work for accounts whose extra usage has
        no monthly limit and can never produce a percentage.
        """
        if not self.settings.alert_extra_usage_spent:
            return

        decimal_places = extra.get('decimal_places')
        places = decimal_places if decimal_places is not None else 2
        spent = used / (10 ** places)

        exceeded = [amount for amount in self.settings.alert_extra_usage_spent if spent >= amount]
        highest_exceeded = max(exceeded) if exceeded else 0
        last_notified = self._notified_thresholds.get('extra_usage_spent', 0)

        if highest_exceeded > last_notified:
            title = T['notify_threshold_title']
            message = T['notify_threshold_extra_usage_spent'].format(used=used_text)
            self._notify_or_defer('threshold_extra_usage_spent', message, title)
            self._run_threshold_command(
                'extra_usage_spent', None, highest_exceeded, extra, title, message,
                extra_used=used_text,
            )
            self._notified_thresholds['extra_usage_spent'] = highest_exceeded
        elif highest_exceeded < last_notified:
            self._notified_thresholds['extra_usage_spent'] = highest_exceeded

    # Event commands

    def _quota_snapshot_env(self, data: dict[str, Any]) -> dict[str, str]:
        """Build environment variables describing the current quota state.

        Emits one ``USAGE_MONITOR_UTILIZATION_<FIELD>`` /
        ``USAGE_MONITOR_RESETS_AT_<FIELD>`` pair per detected quota field, plus
        ``USAGE_MONITOR_EXTRA_USED`` when paid extra usage is enabled and
        ``USAGE_MONITOR_EXTRA_LIMIT`` when it also has a monthly limit (an
        uncapped account has no limit to report).  Shared by startup,
        reset, and double-click commands.
        """
        env_vars: dict[str, str] = {}
        for key, entry in data.items():
            if key == 'extra_usage' or not is_active_quota(key, entry):
                continue
            env_vars[f'USAGE_MONITOR_UTILIZATION_{key.upper()}'] = str(round(entry.get('utilization', 0) or 0))
            env_vars[f'USAGE_MONITOR_RESETS_AT_{key.upper()}'] = entry.get('resets_at') or ''

        extra = data.get('extra_usage') or {}
        if extra.get('is_enabled'):
            limit = extra.get('monthly_limit', 0) or 0
            used = extra.get('used_credits', 0) or 0
            currency = extra.get('currency')
            decimal_places = extra.get('decimal_places')
            env_vars['USAGE_MONITOR_EXTRA_USED'] = format_credits(used, currency, decimal_places)
            if limit > 0:
                env_vars['USAGE_MONITOR_EXTRA_LIMIT'] = format_credits(limit, currency, decimal_places)

        return env_vars

    def _run_startup_command(self, data: dict[str, Any]) -> None:
        """Run the user-configured startup command if set.

        Fires once after the first successful API update.  Receives the
        full quota state so the command can decide what to do (e.g. only
        ping Claude when no five-hour session is active).
        """
        if not self.settings.on_startup_command:
            return

        env_vars = {
            'USAGE_MONITOR_PROVIDER': self.provider.provider_id,
            'USAGE_MONITOR_EVENT': 'startup',
            **self._quota_snapshot_env(data),
        }
        run_event_command(self.settings.on_startup_command, env_vars)

    def _run_double_click_command(self) -> None:
        """Run the user-configured double-click command if set.

        Receives the latest quota state (from the most recent successful
        update) so the command can act on current usage, mirroring the
        startup command's environment.  A double-click is a user-driven
        action, so a command that exits with a non-zero code surfaces its
        stderr in an error dialog (``capture_output``) instead of failing
        silently - unlike the automatic reset/threshold/startup commands.
        The dialog is limited to failures right after the launch
        (``report_late_failures=False``): this command usually starts an app
        the user keeps open, and its exit code once that app closes says
        nothing about the command being configured correctly.
        """
        if not self.settings.on_double_click_command:
            return

        env_vars = {
            'USAGE_MONITOR_PROVIDER': self.provider.provider_id,
            'USAGE_MONITOR_EVENT': 'double_click',
            **self._quota_snapshot_env(self._last_response),
        }
        run_event_command(self.settings.on_double_click_command, env_vars, capture_output=True, report_late_failures=False)

    def _run_reset_command(
        self, variant: str, pct: float, prev_pct: float, *, data: dict[str, Any], entry: dict[str, Any],
    ) -> None:
        """Run the user-configured reset command if set."""
        if not self.settings.on_reset_command:
            return

        run_event_command(self.settings.on_reset_command, {
            'USAGE_MONITOR_PROVIDER': self.provider.provider_id,
            'USAGE_MONITOR_EVENT': 'reset',
            'USAGE_MONITOR_VARIANT': variant,
            'USAGE_MONITOR_UTILIZATION': str(round(pct)),
            'USAGE_MONITOR_PREV_UTILIZATION': str(round(prev_pct)),
            'USAGE_MONITOR_UTILIZATION_FIVE_HOUR': '0',
            'USAGE_MONITOR_RESETS_AT_FIVE_HOUR': '',
            'USAGE_MONITOR_UTILIZATION_SEVEN_DAY': '0',
            'USAGE_MONITOR_RESETS_AT_SEVEN_DAY': '',
            **self._quota_snapshot_env(data),
            'USAGE_MONITOR_RESETS_AT': entry.get('resets_at') or '',
            'USAGE_MONITOR_TITLE': self._notification_text('notify_reset_title'),
            'USAGE_MONITOR_MESSAGE': self._notification_text('notify_reset_provider'),
        })

    def _run_threshold_command(
        self, variant: str, pct: float | None, threshold: float,
        entry: dict[str, Any], title: str, message: str,
        *, extra_used: str = '', extra_limit: str = '',
    ) -> None:
        """Run the user-configured threshold command if set.

        Skipped on the first update (before ``_first_update_done`` is set)
        so that already-exceeded thresholds at app startup do not trigger
        commands.  Notifications still fire - commands react to *events*,
        not *state*.

        ``pct`` is None for spend-amount alerts, which have no utilization
        percentage; ``USAGE_MONITOR_UTILIZATION`` is omitted from the
        environment in that case.
        """
        if not self.settings.on_threshold_command or not self._first_update_done:
            return

        env_vars = {
            'USAGE_MONITOR_PROVIDER': self.provider.provider_id,
            'USAGE_MONITOR_EVENT': 'threshold',
            'USAGE_MONITOR_VARIANT': variant,
        }
        if pct is not None:
            env_vars['USAGE_MONITOR_UTILIZATION'] = str(round(pct))
        env_vars.update({
            'USAGE_MONITOR_THRESHOLD': str(round(threshold)),
            'USAGE_MONITOR_RESETS_AT': entry.get('resets_at') or '',
            'USAGE_MONITOR_TITLE': title,
            'USAGE_MONITOR_MESSAGE': message,
        })
        if extra_used:
            env_vars['USAGE_MONITOR_EXTRA_USED'] = extra_used
        if extra_limit:
            env_vars['USAGE_MONITOR_EXTRA_LIMIT'] = extra_limit

        run_event_command(self.settings.on_threshold_command, env_vars)

    # Polling

    def _reset_offsets(self) -> list[float]:
        """Return seconds until each known reset, including overdue resets."""
        return reset_offsets(self._last_response, datetime.now(timezone.utc))

    def _seconds_until_next_reset(self) -> float | None:
        """Return seconds until the earliest upcoming quota reset, or None."""
        upcoming = [seconds for seconds in self._reset_offsets() if seconds > 0]
        return min(upcoming) if upcoming else None

    def _reset_overdue(self) -> bool:
        """Return whether the last provider response still names a past reset."""
        return any(seconds <= 0 for seconds in self._reset_offsets())

    def _account_switched(self) -> bool:
        """Return whether the current credentials belong to a different account.

        Probes the account profile with the token now in the credentials
        file (bypassing the 429 backoff, since a freshly selected account
        cannot be the source of that rate limit) and compares its UUID
        against the last seen one.  Returns False until a baseline UUID is
        known, so the first successful update is never taken for a switch.
        """
        if self._prev_account_uuid is None:
            return False

        self.provider.refresh_profile(self.cache)
        profile = self.cache.profile
        current_uuid = (profile.get('account') or {}).get('uuid') if isinstance(profile, dict) else None

        return current_uuid is not None and current_uuid != self._prev_account_uuid

    def _reset_aligned_poll_target(self, next_reset: float) -> float:
        """Return the absolute time for a poll landing just after a reset.

        Clamped to the cache cooldown (``last_success_time + POLL_FAST``) so
        the confirming poll never fires before a fresh fetch is permitted.

        Parameters
        ----------
        next_reset : float
            Seconds until the upcoming reset.
        """
        target = time.time() + next_reset + RESET_BUFFER
        last = self.cache.last_success_time
        if last is not None:
            target = max(target, last + self.settings.poll_fast)

        return target

    def _safe_poll_target(self, target: float) -> float:
        """Keep a proposed target from delaying a reset-confirming poll."""
        next_reset = self._seconds_until_next_reset()
        if next_reset is None:
            return target
        reset_epoch = time.time() + next_reset
        aligned = self._reset_aligned_poll_target(next_reset)
        danger = self.settings.poll_fast - RESET_BUFFER
        if target > aligned or reset_epoch - danger < target < reset_epoch:
            return aligned
        return target

    def _base_poll_interval(self) -> int:
        """Return the cadence set by the current provider response."""
        data = self._last_response
        if data.get('rate_limited'):
            remaining = self.cache.rate_limit_remaining
            return max(math.ceil(remaining), self.settings.poll_interval) if remaining > 0 else self.settings.poll_interval
        if 'error' in data:
            return self.settings.poll_error
        if self._fast_polls_remaining > 0:
            return self.settings.poll_fast
        return self.settings.poll_interval

    def _calculate_poll_interval(self) -> int:
        """Determine the next poll interval based on current state.

        Returns
        -------
        int
            Seconds to wait before the next poll.
        """
        interval = self._base_poll_interval()
        if self._polling_throttled() and not self._reset_overdue():
            interval = max(interval, self.settings.idle_interval)

        # Align the next poll around an imminent reset for faster feedback.
        # The confirming poll is placed just after the reset; a follow-up uses
        # POLL_FAST regardless of user activity (quota was likely exhausted).
        next_reset = self._seconds_until_next_reset()
        interval, aligned = _align_to_reset(interval, next_reset, self.settings.poll_fast)
        if aligned:
            self._fast_polls_remaining = max(self._fast_polls_remaining, 2)

        return interval

    def _is_user_away(self) -> bool:
        """Return True if the user is idle or the workstation is locked."""
        if is_workstation_locked():
            return True
        return self.settings.idle_pause > 0 and get_idle_seconds() >= self.settings.idle_pause

    def _polling_throttled(self) -> bool:
        """Reduce polling while away unless the popup is visible on screen."""
        if self._popup_open and not (is_workstation_locked() or is_screensaver_running()):
            return False
        return self._is_user_away()

    def poll_loop(self) -> None:
        """Poll this provider in a loop with adaptive intervals.

        Polls less often while away, but continues to detect resets and
        account switches. Returning to an uncovered popup restores cadence.
        """
        revision_seen = self.provider.auth_revision()
        self.cache.ensure_profile()
        force_next = False
        while self.running:
            maintenance = self.provider.run_maintenance()
            if maintenance and self.settings.notify_update and getattr(maintenance, 'updated', False):
                self._notify(
                    self._notification_text('notify_update_provider', old=maintenance.old_version, new=maintenance.new_version),
                    self._notification_text('notify_update_provider_title'),
                )

            if self._last_response.get('auth_error') or self._last_response.get('no_auth'):
                self._auth_error_streak += 1
                if self._auth_error_streak % 10 == 0:
                    self.provider.recycle_transport()
            else:
                self._auth_error_streak = 0

            self.update(force=force_next)
            force_next = False
            interval = self._calculate_poll_interval()

            target = time.time() + interval
            self._next_poll_time = target
            last_success_seen = self.cache.last_success_time
            throttled_seen = self._polling_throttled()
            while self.running and time.time() < target:
                time.sleep(1)

                # React to a credentials token change between polls. A switch to
                # a different account forces an immediate refresh (bypassing the
                # cooldown) so the new account's usage shows right away. A token
                # change while the last fetch failed auth is retried at once so a
                # freshly refreshed token recovers usage and profile without
                # waiting out the error cadence or needing a restart.
                current_revision = self.provider.auth_revision()
                if current_revision != revision_seen:
                    revision_seen = current_revision
                    if self._account_switched():
                        force_next = True
                        break
                    if self._last_response.get('auth_error') or self._last_response.get('no_auth'):
                        break

                # Re-anchor the wait target after a backward clock jump -
                # otherwise the poll would stall until the wall clock catches
                # up with the pre-jump target, potentially for hours.  The
                # bound leaves room for reset-aligned targets, which may lie
                # up to roughly POLL_FAST past a normal interval.
                if target - time.time() > interval + self.settings.poll_fast:
                    target = time.time() + interval
                    self._next_poll_time = target

                # If another thread (popup) fetched successfully, push the next
                # poll a full interval past that fetch to avoid a redundant one.
                # Only react to an actual new fetch (last_success advanced), not
                # to a target the idle-return path lowered on its own.
                lst = self.cache.last_success_time
                if lst is not None and (last_success_seen is None or lst > last_success_seen):
                    last_success_seen = lst
                    target = self._safe_poll_target(max(target, lst + interval))
                    self._next_poll_time = target

                # Show notifications deferred while the user was away as soon
                # as they are present, even when the away branch below is
                # never entered (the user returned in the short gap between a
                # deferral and this loop's next away check).
                if self._deferred_notifications and not self._is_user_away():
                    self._flush_deferred_notifications()

                # Pull a throttled target forward when the user returns or
                # opens the popup, without consuming the pre-reset cooldown.
                throttled_now = self._polling_throttled()
                if throttled_seen and not throttled_now:
                    interval = self._calculate_poll_interval()
                    lst = self.cache.last_success_time
                    resumed = time.time() if lst is None else lst + interval
                    target = min(target, self._safe_poll_target(resumed))
                    self._next_poll_time = target
                throttled_seen = throttled_now

    # Lifecycle

    def _on_icon_ready(self, icon: Any) -> None:
        """Called by pystray in a separate thread once the tray icon is set up."""
        self._poll_thread = threading.current_thread()
        self._icon_ready.set()
        if not self.running:
            return
        try:
            icon.visible = True
            if getattr(sys, 'frozen', False):
                sync_autostart_path()
            if not self.provider.has_authentication():
                message = getattr(self.provider, 'no_auth_message', f"{T['warn_no_token']}\n{T['warn_login']}")
                self._notify(message, f'{self.provider.display_name} Usage')
            threading.Thread(target=watch_theme_change, args=(self._on_theme_changed,), daemon=True).start()
            self.poll_loop()
        except Exception:
            crash_log(traceback.format_exc())

    def run(self) -> None:
        self.icon.run(setup=self._on_icon_ready)

    def start_detached(self) -> None:
        """Run the Win32 message pump independently and retain its thread for shutdown."""
        # pystray.run_detached discards the thread handle and stop() only posts
        # WM_STOP. Own the equivalent Windows thread so we can confirm exit.
        worker = threading.Thread(target=self.run, name=f'{self.provider.provider_id}-tray', daemon=True)
        worker.start()
        self._icon_thread = worker

    def stop(self) -> None:
        """Stop this monitor's poll loop and Win32 tray message pump."""
        self.running = False
        worker = self._icon_thread
        if worker is not None and worker.is_alive() and not self._icon_ready.wait(_ICON_TIMEOUT):
            raise TimeoutError('Tray did not finish starting')
        self.icon.stop()
        if worker is not None:
            worker.join(_ICON_TIMEOUT)
            if worker.is_alive():
                raise TimeoutError('Tray pump did not stop')
        # pystray logs a warning and returns on setup-thread timeout.
        if self._poll_thread is not None and self._poll_thread.is_alive():
            raise TimeoutError('Tray polling thread did not stop')


def crash_log(msg: str) -> None:
    """Show a crash message box (for windowless EXE builds)."""
    ctypes.windll.user32.MessageBoxW(0, msg[:2000], 'Usage Monitor for Claude and Codex - Error', 0x10)
