# -*- mode: python ; coding: utf-8 -*-
"""MeshTrack PyInstaller spec (onedir, Windows). Запуск:
..\\..\\.venv\\Scripts\\pyinstaller --noconfirm installer\\win\\MeshTrack.spec
"""
import os

from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VarFileInfo,
    VarStruct,
    VSVersionInfo,
)

SPEC_DIR = os.path.dirname(os.path.abspath(SPEC))
ROOT = os.path.abspath(os.path.join(SPEC_DIR, "..", ".."))

VERSION_FILE = os.path.join(ROOT, "meshtrack", "VERSION")
with open(VERSION_FILE, encoding="utf-8") as version_fh:
    VERSION = version_fh.read().strip()

_version_parts = [int(part) for part in VERSION.split(".")]
if not 1 <= len(_version_parts) <= 4:
    raise SystemExit(f"Некорректная версия в {VERSION_FILE}: {VERSION!r}")
VERSION_PARTS = tuple(_version_parts + [0] * (4 - len(_version_parts)))

version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=VERSION_PARTS, prodvers=VERSION_PARTS),
    kids=[
        StringFileInfo(
            [
                StringTable(
                    "040904B0",
                    [
                        StringStruct("CompanyName", "MeshTrack"),
                        StringStruct("FileDescription", "MeshTrack Desktop"),
                        StringStruct("FileVersion", VERSION),
                        StringStruct("InternalName", "MeshTrack"),
                        StringStruct("LegalCopyright", "MIT License"),
                        StringStruct("OriginalFilename", "MeshTrack.exe"),
                        StringStruct("ProductName", "MeshTrack Desktop"),
                        StringStruct("ProductVersion", VERSION),
                    ],
                )
            ]
        ),
        VarFileInfo([VarStruct("Translation", [0x0409, 0x04B0])]),
    ],
)

datas = [
    (os.path.join(ROOT, "assets", "web"), "assets/web"),
    (os.path.join(ROOT, "assets", "licenses"), "assets/licenses"),
    (os.path.join(ROOT, "assets", "wizard_watermark.png"), "assets"),
    (os.path.join(ROOT, "assets", "app-icon.png"), "assets"),
    (os.path.join(ROOT, "meshtrack", "i18n_data"), "meshtrack/i18n_data"),
    (VERSION_FILE, "meshtrack"),
]

hiddenimports = []

a = Analysis(
    [os.path.join(ROOT, "run_meshtrack.py")],
    pathex=[ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="MeshTrack",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=[os.path.join(ROOT, "assets", "app.ico")],
    version=version_info,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="MeshTrack",
)