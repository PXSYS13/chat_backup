# -*- mode: python ; coding: utf-8 -*-
"""Cross-platform PyInstaller spec for Чат БК (Windows ChatBK.exe, macOS ChatBK.app, Linux ChatBK)."""

from __future__ import annotations

from pathlib import Path
import sys

from PyInstaller.utils.hooks import collect_dynamic_libs

ROOT = Path(SPECPATH).resolve()

datas = [
    (str(ROOT / "chatbk" / "web" / "templates"), "chatbk/web/templates"),
    (str(ROOT / "chatbk" / "web" / "static"), "chatbk/web/static"),
]

binaries = []
hiddenimports = [
    "chatbk",
    "chatbk.__main__",
    "chatbk.parsers.base",
    "chatbk.parsers.whatsapp",
    "chatbk.parsers.telegram",
    "chatbk.core.models",
    "chatbk.core.db",
    "chatbk.core.dedup",
    "chatbk.core.media",
    "chatbk.core.merge",
    "chatbk.core.importer",
    "chatbk.core.stats",
    "chatbk.export",
    "chatbk.export.portable",
    "chatbk.export.pdf",
    "chatbk.export.txt",
    "chatbk.web",
    "chatbk.web.server",
    "chatbk.web.qrcode_svg",
    "chatbk.web.phone_transfer",
]

try:
    import ijson  # noqa: F401

    hiddenimports += [
        "ijson",
        "ijson.common",
        "ijson.utils",
        "ijson.compat",
        "ijson.backends",
        "ijson.backends.python",
        "ijson.backends.yajl2_c",
        "ijson.backends._yajl2",
    ]
    binaries += collect_dynamic_libs("ijson")
except Exception:
    # Pure-Python streaming fallback works even when ijson is unavailable.
    pass

excludes = [
    "tkinter",
    "_tkinter",
    "pytest",
    "_pytest",
    "unittest",
    "pydoc",
    "doctest",
    "test",
    "ijson.backends.yajl2_cffi",
    "cffi",
    "pycparser",
    "setuptools",
    "pkg_resources",
]

block_cipher = None

a = Analysis(
    [str(ROOT / "scripts" / "chatbk_entry.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

if sys.platform == "darwin":
    # macOS .app bundle uses onedir layout for fast startup without per-launch extraction.
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="ChatBK",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        disable_windowed_traceback=False,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.zipfiles,
        a.datas,
        strip=False,
        upx=False,
        upx_exclude=[],
        name="ChatBK",
    )
    app = BUNDLE(
        coll,
        name="ChatBK.app",
        icon=None,
        bundle_identifier="ru.pxsys13.chatbk",
        info_plist={
            "CFBundleDisplayName": "Чат БК",
            "CFBundleName": "ChatBK",
            "CFBundleShortVersionString": "0.1.0",
            "CFBundleVersion": "0.1.0",
            "NSHighResolutionCapable": True,
        },
    )
elif sys.platform == "win32":
    # Windows single standalone executable (dist/ChatBK.exe); console=True shows URL & Ctrl+C clearly.
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.zipfiles,
        a.datas,
        [],
        name="ChatBK",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        upx_exclude=[],
        runtime_tmpdir=None,
        console=True,
        disable_windowed_traceback=False,
    )
elif sys.platform.startswith("linux"):
    # Linux single standalone executable (dist/ChatBK); console=True shows URL & Ctrl+C clearly.
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.zipfiles,
        a.datas,
        [],
        name="ChatBK",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        upx_exclude=[],
        runtime_tmpdir=None,
        console=True,
        disable_windowed_traceback=False,
    )
else:
    # Fallback single standalone executable for other POSIX targets.
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.zipfiles,
        a.datas,
        [],
        name="ChatBK",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        upx_exclude=[],
        runtime_tmpdir=None,
        console=True,
        disable_windowed_traceback=False,
    )
