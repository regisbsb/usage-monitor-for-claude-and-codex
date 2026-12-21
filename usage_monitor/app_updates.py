"""Shared, user-confirmed WinSparkle updates for the installed monitor."""
from __future__ import annotations

import _winapi
import base64
import ctypes
import hashlib
import logging
import msvcrt
import os
import re
import subprocess
import sys
import threading
import urllib.parse
import urllib.request
import webbrowser
import winreg
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import BinaryIO, Callable

from . import __version__

__all__ = ['AppUpdates']

log = logging.getLogger(__name__)
_RELEASES = 'https://github.com/regisbsb/usage-monitor-for-claude-and-codex/releases/latest'
_FEED = b'https://github.com/regisbsb/usage-monitor-for-claude-and-codex/releases/latest/download/appcast.xml'
_INSTALL_KEY = r'Software\UsageMonitorForClaudeAndCodex'
_EXE = 'UsageMonitorForClaudeAndCodex.exe'
_SETUP = 'UsageMonitorForClaudeAndCodex-Setup.exe'
# x64/Release/WinSparkle.dll in the verified WinSparkle 0.9.4 archive.
_DLL_SHA256 = '9b43b1c16ee39fb9a91b5bd75138767898779510e0836be2919250607cdbe8ab'
_TOOL_SHA256 = '0c5412c481be6146313a2af46cce4a928913c94754763a75bb11ef15c9097cc3'
_SPARKLE = '{http://www.andymatuschak.org/xml-namespaces/sparkle}'
_FEED_LIMIT = 512 * 1024
_INSTALL_CALLBACK = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_wchar_p)
_NOTIFY_CALLBACK = ctypes.CFUNCTYPE(None)


def _temp_directory() -> Path:
    """Resolve the same Windows temporary directory that WinSparkle uses."""
    buffer = ctypes.create_unicode_buffer(261)
    size = ctypes.windll.kernel32.GetTempPathW(len(buffer), buffer)
    if not 0 < size < len(buffer):
        raise OSError('Cannot locate the Windows temporary directory')
    return Path(buffer.value).resolve(strict=True)


def _installation() -> tuple[Path, bool] | None:
    """Match the running frozen EXE to this user's installed copy, including its location."""
    if not getattr(sys, 'frozen', False):
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _INSTALL_KEY) as key:
            directory, kind = winreg.QueryValueEx(key, 'InstallDir')
            if kind != winreg.REG_SZ or not Path(directory).is_absolute():
                return None
            if Path(sys.executable) != Path(directory) / _EXE:
                return None
            try:
                value, kind = winreg.QueryValueEx(key, 'CheckForAppUpdates')
            except FileNotFoundError:
                return Path(directory), False
            return Path(directory), kind == winreg.REG_DWORD and value == 1
    except (OSError, ValueError):
        return None


def _open_locked(path: Path) -> BinaryIO:
    """Allow reads only, preventing replacement or modification while the file is in use."""
    # Unlike a Python open(), FILE_SHARE_READ denies concurrent write and delete access.
    handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 1, 0, _winapi.OPEN_EXISTING, 0, 0)
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        _winapi.CloseHandle(handle)
        raise
    return os.fdopen(descriptor, 'rb')


def _load_library() -> tuple[ctypes.CDLL, bytes]:
    """Load only the bundled x64 DLL and require acceptance of the embedded release key."""
    # Both resources come from the one-file archive, never the install/config directory.
    directory = Path(sys._MEIPASS) / 'updates'
    key = (directory / 'winsparkle.pub').read_bytes().strip()
    raw = base64.b64decode(key, validate=True)
    if len(raw) != 32 or not any(raw) or base64.b64encode(raw) != key:
        raise ValueError('Invalid release public key')
    path = directory / 'WinSparkle.dll'
    with _open_locked(path) as binary:
        if hashlib.sha256(binary.read()).hexdigest() != _DLL_SHA256:
            raise ValueError('Unexpected WinSparkle binary')
        dll = ctypes.CDLL(str(path), winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32 for dependencies
    dll.win_sparkle_set_eddsa_public_key.argtypes = [ctypes.c_char_p]
    dll.win_sparkle_set_eddsa_public_key.restype = ctypes.c_int
    if dll.win_sparkle_set_eddsa_public_key(key) != 1:
        raise ValueError('WinSparkle rejected the release public key')
    return dll, key


class _ReleaseRedirects(urllib.request.HTTPRedirectHandler):
    """Allow only GitHub Release redirects for the final signature check."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urlsplit(newurl)
        if target.scheme != 'https' or target.netloc not in ('github.com', 'release-assets.githubusercontent.com', 'objects.githubusercontent.com'):
            raise ValueError('Unexpected release redirect')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _release_signature(size: int) -> str:
    """Obtain the stable signature again because WinSparkle passes only the path."""
    opener = urllib.request.build_opener(_ReleaseRedirects())
    with opener.open(_FEED.decode('ascii'), timeout=5) as response:
        document = response.read(_FEED_LIMIT + 1)
    if len(document) > _FEED_LIMIT or b'<!' in document or b'\0' in document:
        raise ValueError('Unexpected update feed')
    items = ET.fromstring(document.decode('utf-8')).findall('./channel/item')
    if len(items) != 1:
        raise ValueError('Expected one stable update')
    item = items[0]
    version = item.findtext(_SPARKLE + 'shortVersionString') or ''
    if not re.fullmatch(r'(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}', version):
        raise ValueError('Invalid update version')
    if tuple(map(int, version.split('.'))) <= tuple(map(int, __version__.split('.'))):
        raise ValueError('Expected a newer application version')
    enclosure, = item.findall('enclosure')
    signature = enclosure.get(_SPARKLE + 'edSignature', '')
    url = _RELEASES.removesuffix('/latest') + f'/download/v{version}/{_SETUP}'
    if (enclosure.get('url') != url or enclosure.get('length') != str(size) or
            enclosure.get(_SPARKLE + 'os') != 'windows-x64' or not re.fullmatch(r'[A-Za-z0-9+/]{86}==', signature)):
        raise ValueError('Unexpected installer metadata')
    return signature


def _verify_locked_installer(path: Path, file: BinaryIO, public_key: bytes) -> bool:
    """Recheck the locked download after the user has finished reading the prompt."""
    signature = _release_signature(os.fstat(file.fileno()).st_size)
    tool = Path(sys._MEIPASS) / 'updates' / 'winsparkle-tool.exe'
    with _open_locked(tool) as verifier:
        if hashlib.sha256(verifier.read()).hexdigest() != _TOOL_SHA256:
            return False
        result = subprocess.run(
            [str(tool), 'verify', '--public-key', public_key.decode('ascii'), '--signature', signature, str(path)],
            cwd=tool.parent, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=15, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return result.returncode == 0


class AppUpdates:
    """Coordinate both tray menus and postpone installer launch until the supervisor confirms shutdown."""

    def __init__(self, request_install: Callable[[], bool], *, automatic: bool | None = None) -> None:
        self._request_install = request_install
        self._automatic = automatic
        self._lock = threading.Lock()
        self._started = False
        self._stopped = False
        self._cleaned = False
        self._dll: ctypes.CDLL | None = None
        self._public_key: bytes | None = None
        self._checking = threading.Event()
        self._pending: tuple[Path, BinaryIO] | None = None
        # WinSparkle retains the C pointers and calls them on its own threads.
        self._on_install = _INSTALL_CALLBACK(self._accept_installer)
        self._on_found = _NOTIFY_CALLBACK(self._checking.set)
        self._on_dismissed = _NOTIFY_CALLBACK(self._checking.clear)

    def start(self) -> None:
        """Initialize once after startup, using the explicit setting or the installer's opt-in."""
        with self._lock:
            if self._started or self._stopped:
                return
            self._started = True
            installation = _installation()
            if installation is None:
                return
            automatic = installation[1] if self._automatic is None else self._automatic
            try:
                dll, self._public_key = _load_library()
                self._configure(dll, automatic)
                dll.win_sparkle_init()
                self._dll = dll
            except (AttributeError, OSError, ValueError, ctypes.ArgumentError):
                # A missing package or invalid key must never enable unsigned native updates.
                log.warning('Application updates unavailable; manual checks open GitHub Releases')

    def _configure(self, dll: ctypes.CDLL, automatic: bool) -> None:
        """Bind the documented cdecl API before allowing any native checks."""
        for function, arguments in (
            (dll.win_sparkle_set_appcast_url, [ctypes.c_char_p]),
            (dll.win_sparkle_set_registry_path, [ctypes.c_char_p]),
            (dll.win_sparkle_set_app_details, [ctypes.c_wchar_p] * 3),
            (dll.win_sparkle_set_app_build_version, [ctypes.c_wchar_p]),
            (dll.win_sparkle_set_user_run_installer_callback, [_INSTALL_CALLBACK]),
            (dll.win_sparkle_set_did_find_update_callback, [_NOTIFY_CALLBACK]),
            (dll.win_sparkle_set_update_dismissed_callback, [_NOTIFY_CALLBACK]),
            (dll.win_sparkle_set_update_check_interval, [ctypes.c_int]),
            (dll.win_sparkle_set_automatic_check_for_updates, [ctypes.c_int]),
            (dll.win_sparkle_init, []),
            (dll.win_sparkle_cleanup, []),
            (dll.win_sparkle_check_update_with_ui, []),
        ):
            function.argtypes = arguments
            function.restype = None
        dll.win_sparkle_get_automatic_check_for_updates.argtypes = []
        dll.win_sparkle_get_automatic_check_for_updates.restype = ctypes.c_int
        dll.win_sparkle_set_app_details('Usage Monitor contributors', 'Usage Monitor for Claude and Codex', __version__)
        dll.win_sparkle_set_app_build_version(f'{__version__}.0')
        dll.win_sparkle_set_registry_path(rb'Software\UsageMonitorForClaudeAndCodex\WinSparkle')
        dll.win_sparkle_set_appcast_url(_FEED)
        dll.win_sparkle_set_user_run_installer_callback(self._on_install)
        dll.win_sparkle_set_did_find_update_callback(self._on_found)
        dll.win_sparkle_set_update_dismissed_callback(self._on_dismissed)
        dll.win_sparkle_set_update_check_interval(86400)
        dll.win_sparkle_set_automatic_check_for_updates(int(automatic))
        if dll.win_sparkle_get_automatic_check_for_updates() != int(automatic):
            raise ValueError('Automatic update preference could not be applied')

    def check(self) -> None:
        """Show one manual check across both icons, or open the portable release page."""
        with self._lock:
            if self._stopped or self._pending or self._checking.is_set():
                return
            if self._dll is not None:
                self._checking.set()
                self._dll.win_sparkle_check_update_with_ui()
                return
        webbrowser.open(_RELEASES)

    def _accept_installer(self, filename: str) -> int:
        """Handle the user's verified download, without letting WinSparkle launch it directly."""
        # 0 would execute the feed's default command. Return 1 for a deferred handoff
        # or -1 for *every* error, including exceptions inside this ctypes callback.
        try:
            path = Path(filename)
            if not path.is_absolute() or path.name != _SETUP:
                return -1
            if not re.fullmatch(r'Update-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', path.parent.name):
                return -1
            expected = _temp_directory() / path.parent.name / _SETUP
            if path.resolve(strict=True) != expected or path.parent.is_junction() or path.parent.is_symlink() or path.is_symlink():
                return -1
            path = expected
            with self._lock:
                key = self._public_key
                if self._stopped or self._dll is None or key is None or self._pending is not None:
                    return -1
            file = _open_locked(path)
            accepted = False
            try:
                if not _verify_locked_installer(path, file, key):
                    return -1
                with self._lock:
                    if not self._stopped and self._pending is None and self._request_install():
                        self._pending = path, file
                        accepted = True
                        return 1
            finally:
                if not accepted:
                    file.close()
        except Exception:
            log.warning('Application update handoff failed')
        return -1

    def stop(self) -> None:
        """Shut down WinSparkle once, allowing outstanding callbacks to observe the stop."""
        with self._lock:
            if self._cleaned:
                return
            self._stopped = True
            dll = self._dll
        # Native cleanup may join a UI callback. Never hold its lock during cleanup.
        if dll is not None:
            dll.win_sparkle_cleanup()
        with self._lock:
            self._cleaned = True

    def launch_installer(self, claude_dir: Path, codex_home: Path, verbose: bool) -> bool:
        """Start Setup once after verified process-wide shutdown, preserving the restart context."""
        with self._lock:
            if not self._cleaned or self._pending is None:
                return False
            path, file = self._pending
            self._pending = None
        with file:
            installation = _installation()
            if installation is None:
                return False
            env = {key: value for key, value in os.environ.items() if not key.startswith(('_PYI_', '_MEI'))}
            env.update(
                PYINSTALLER_RESET_ENVIRONMENT='1',
                CLAUDE_CONFIG_DIR=str(claude_dir),
                CODEX_HOME=str(codex_home),
                USAGE_MONITOR_UPDATE_VERBOSE='1' if verbose else '0',
            )
            try:
                subprocess.Popen(
                    [str(path), '/UPDATE', '/NORESTART', '/SILENT', '/SP-', f'/DIR={installation[0]}'],
                    cwd=path.parent, env=env, creationflags=subprocess.CREATE_NO_WINDOW,
                )
            except OSError:
                log.warning('Could not launch the application installer')
                return False
        return True
