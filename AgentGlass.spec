# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path

here = Path(SPECPATH)
web_datas = [
    (str(here / 'web_assets' / 'index.html'), 'web_assets'),
    (str(here / 'web_assets' / 'app.js'), 'web_assets'),
    (str(here / 'web_assets' / 'style.css'), 'web_assets'),
]
fonts_dir = here / 'web_assets' / 'fonts'
if fonts_dir.is_dir():
    for font_file in fonts_dir.glob('*.woff2'):
        web_datas.append((str(font_file), 'web_assets/fonts'))

a = Analysis(
    [str(here / 'web_dashboard.py')],
    pathex=[str(here)],
    binaries=[],
    datas=[(str(here / 'quota_glass.ico'), '.'), (str(here / 'ssh_status_tray.py'), '.'), (str(here / 'icons'), 'icons')] + web_datas,
    hiddenimports=['headless_backend', 'antigravity_quota', 'heatmap_cache', 'server_occupancy', 'ssh_status_tray', 'collector', 'session_probe', 'server_profiles'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['webview.platforms.qt','webview.platforms.cef','webview.platforms.gtk',
              'webview.platforms.cocoa','PySide6','shiboken6','tkinter','unittest','pytest',
              'fontTools','brotli','ruff'],
    noarchive=False,
)
# PyInstaller can pick up Poppler's ICU DLLs from the desktop runtime PATH.
# Those DLLs do not export the functions required by Qt6Core on Windows.
a.binaries = [
    item for item in a.binaries
    if Path(item[0]).name.lower() not in {'icuuc.dll', 'icudt78.dll'}
]
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='AgentGlass',
    icon=str(here / 'quota_glass.ico'),
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
