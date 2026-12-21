"""Run the application's installer verifier offline against the real signed fixture."""
from __future__ import annotations

import io
import sys
from pathlib import Path
from unittest.mock import patch

__all__ = ['main']


def main() -> None:
    """Use the disposable build inputs, including the x64 DLL and actual signing tool."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from usage_monitor import app_updates

    root = Path(sys.argv[1]).resolve(strict=True)
    fixture = root / 'UsageMonitorForClaudeAndCodex-Setup.exe'
    feed = (root / 'appcast.xml').read_bytes()
    with patch.object(sys, '_MEIPASS', str(root), create=True), patch.object(app_updates, '__version__', '0.0.0'), \
            patch.object(app_updates.urllib.request, 'build_opener') as opener:
        _, key = app_updates._load_library()
        opener.return_value.open.side_effect = lambda *args, **kwargs: io.BytesIO(feed)
        with app_updates._open_locked(fixture) as locked:
            if not app_updates._verify_locked_installer(fixture, locked, key):
                raise RuntimeError('The runtime verifier refused the signed installer')
        # Preserve the size so metadata checks alone cannot explain rejection.
        with fixture.open('r+b') as stream:
            byte = stream.read(1)
            stream.seek(0)
            stream.write(bytes([byte[0] ^ 1]))
        with app_updates._open_locked(fixture) as locked:
            if app_updates._verify_locked_installer(fixture, locked, key):
                raise RuntimeError('The runtime verifier accepted a changed installer')


if __name__ == '__main__':
    main()
