"""Run the packaged Windows monitor with two isolated, synthetic provider states."""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import os
import shutil
import socket
import subprocess
import sys
import sysconfig
import tempfile
import time
import winreg
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from typing import Iterator

__all__ = ['main']

_ROOT = Path(__file__).resolve().parents[2]
_USER = ctypes.WinDLL('user32', use_last_error=True)
_ENUM = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
_USER.EnumWindows.argtypes = [_ENUM, wt.LPARAM]
_USER.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
_USER.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
_USER.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]


@contextmanager
def _preserve_notification_identity(directory: Path) -> Iterator[None]:
    """Restore only the notification values written by this isolated run."""
    key_path = r'Software\Classes\AppUserModelId\UsageMonitorForClaudeAndCodex'
    names = ('DisplayName', 'IconUri')
    saved = {}
    existed = False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            existed = True
            for name in names:
                try:
                    saved[name] = winreg.QueryValueEx(key, name)
                except FileNotFoundError:
                    pass
    except FileNotFoundError:
        pass
    try:
        yield
    finally:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
                icon, _ = winreg.QueryValueEx(key, 'IconUri')
                if Path(icon).is_relative_to(directory):
                    for name in names:
                        if name in saved:
                            value, kind = saved[name]
                            winreg.SetValueEx(key, name, 0, kind, value)
                        else:
                            winreg.DeleteValue(key, name)
                    if not existed and winreg.QueryInfoKey(key)[:2] == (0, 0):
                        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key_path)
        except FileNotFoundError:
            pass


def _host_window(pids: set[int]) -> int | None:
    """Find the one WinForms host that owns both pystray message pumps."""
    windows: dict[int, dict[int, str]] = {}

    @_ENUM
    def collect(hwnd: int, _: int) -> bool:
        pid = wt.DWORD()
        _USER.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids:
            name = ctypes.create_unicode_buffer(256)
            _USER.GetClassNameW(hwnd, name, len(name))
            windows.setdefault(pid.value, {})[hwnd] = name.value
        return True

    if not _USER.EnumWindows(collect, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    for group in windows.values():
        if all(any(name.startswith(f'usage_monitor_{provider}') and name.endswith('SystemTrayIcon') for name in group.values())
               for provider in ('claude', 'codex')):
            for hwnd, name in group.items():
                if name.startswith('WindowsForms10.Window.'):
                    return hwnd
    return None


def _ready(port: int) -> bool:
    """Require successful synthetic Codex quotas alongside a signed-out Claude."""
    connection = HTTPConnection('127.0.0.1', port, timeout=1)
    try:
        connection.request('GET', '/usage')
        response = connection.getresponse()
        if response.status != 200:
            return False
        providers = json.loads(response.read())['providers']
        return bool(providers['claude']['error'] and not providers['claude']['windows']
                    and not providers['codex']['error'] and providers['codex']['windows'].get('five_hour', {}).get('utilization') == 12)
    except OSError:
        return False
    finally:
        connection.close()


def _exercise(directory: Path, command: list[str], port: int) -> None:
    """Close only the test application's hidden host and check native exit."""
    sys.path.insert(0, str(_ROOT))
    from usage_monitor.providers.codex.app_server import _assign_kill_on_close_job, _close_job_handle, _job_process_ids

    child = subprocess.Popen(command, cwd=directory, creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        job = _assign_kill_on_close_job(int(child._handle))
    except BaseException:
        child.kill()
        child.wait(timeout=10)
        raise
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if child.poll() is not None:
                raise RuntimeError(f'Packaged app exited during startup ({child.returncode})')
            hwnd = _host_window(set(_job_process_ids(job)))
            if hwnd and _ready(port):
                break
            time.sleep(0.2)
        else:
            raise TimeoutError('Two tray pumps and independent provider results were not ready')
        if not _USER.PostMessageW(hwnd, 0x0010, 0, 0):  # WM_CLOSE on the hidden WebView2 host
            raise ctypes.WinError(ctypes.get_last_error())
        if child.wait(timeout=30) != 0:
            raise RuntimeError('The monitor could not confirm clean shutdown')
        deadline = time.monotonic() + 10
        while _job_process_ids(job):
            if time.monotonic() >= deadline:
                raise RuntimeError('A process in the smoke Job survived shutdown')
            time.sleep(0.1)
        if not any(directory.glob('usage-monitor-for-claude-and-codex*.log')):
            raise RuntimeError('Missing adjacent application log')
    finally:
        _close_job_handle(job)
        child.wait(timeout=10)


def _verify_update_bundle(exe: Path, assets: Path) -> None:
    """Check the bytes inside the one-file archive before promoting a release build."""
    from PyInstaller.archive.readers import CArchiveReader

    archive = CArchiveReader(str(exe))
    names = {'WinSparkle.dll', 'winsparkle-tool.exe', 'winsparkle.pub', 'COPYING', 'COPYING.expat'}
    packaged = {Path(key).name for key in archive.toc if Path(key).parts[0] == 'updates'}
    if packaged != names:
        raise RuntimeError('Unexpected or missing release updater files')
    for name in names:
        if archive.extract(str(Path('updates') / name)) != (assets / name).read_bytes():
            raise RuntimeError(f'Bundled {name} differs from the verified release input')


def main() -> None:
    """Run in a disposable directory away from real settings, CLIs and credentials."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--exe', type=Path, help='Test the source package if omitted')
    parser.add_argument('--update-assets', type=Path, help='Check the staged updater, signature verifier, key and notices')
    args = parser.parse_args()
    if args.update_assets:
        if not args.exe:
            parser.error('--update-assets requires --exe')
        _verify_update_bundle(args.exe, args.update_assets)
    with tempfile.TemporaryDirectory(prefix='monitor-smoke-') as temp:
        directory = Path(temp).resolve()
        for name in ('claude', 'codex'):
            (directory / name).mkdir()
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        settings = {
            'language': 'en', 'status_server_port': port, 'status_server_enabled': True, 'check_for_app_updates': False,
            'providers': {'codex': {'auto_update_codex_cli': False}},
        }
        (directory / 'usage-monitor-settings.json').write_text(json.dumps(settings), encoding='utf-8')
        (directory / 'codex.cmd').write_text(
            '@if not "%~1"=="app-server" exit /b 1\n@"%SMOKE_PYTHON%" -I "%SMOKE_SERVER%"\n', encoding='ascii',
        )
        if args.exe:
            command = [str(shutil.copy2(args.exe.resolve(strict=True), directory))]
        else:
            for name in ('usage_monitor', 'locale'):
                shutil.copytree(_ROOT / name, directory / name, ignore=shutil.ignore_patterns('__pycache__'))
            command = [sys._base_executable, '-m', 'usage_monitor']
        command.extend([f'--claude-config-dir={directory / "claude"}', f'--codex-home={directory / "codex"}'])
        for key in tuple(os.environ):
            if key.startswith(('CLAUDE_', 'ANTHROPIC_', 'OPENAI_', 'CODEX_', 'WINSPARKLE_', 'GITHUB_', 'ACTIONS_')) or key in ('PYTHONPATH', 'GH_TOKEN'):
                del os.environ[key]
        os.environ.update({
            'USAGE_MONITOR_CONFIG_DIR': temp, 'TEMP': temp, 'TMP': temp,
            'PATH': os.pathsep.join([temp, str(Path(os.environ['SystemRoot']) / 'System32')]),
            'SMOKE_PYTHON': sys._base_executable, 'SMOKE_SERVER': str(_ROOT / 'tests' / 'fake_app_server.py'),
        })
        if not args.exe:
            # Keep the smoke host itself inside the observation Job, even on
            # machines where a Store venv forwards to another interpreter.
            os.environ['PYTHONPATH'] = sysconfig.get_path('purelib')
        with _preserve_notification_identity(directory):
            _exercise(directory, command, port)
        print('Windows smoke passed: both trays, isolated provider results, clean process exit.')


if __name__ == '__main__':
    main()
