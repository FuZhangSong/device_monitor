# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置（GUI 单文件 exe）。

用法（在项目根目录执行）：
    pyinstaller --noconfirm --clean scripts/build/设备监控工具.spec

spec 位于 scripts/build/，因此用 SPECPATH 反推项目根目录，
保证从任意工作目录执行都能找到 gui_tool.py 与 app/ 下的静态资源。
"""

import os

# SPECPATH 由 PyInstaller 注入，指向本 spec 所在目录
SPEC_DIR = os.path.abspath(SPECPATH)
ROOT = os.path.abspath(os.path.join(SPEC_DIR, "..", ".."))

a = Analysis(
    [os.path.join(ROOT, "gui_tool.py")],
    pathex=[ROOT],
    binaries=[],
    # 静态资源随包分发，解包后落在 app/assets、app/templates（与 app/paths.py 一致）
    datas=[
        (os.path.join(ROOT, "app", "assets"), os.path.join("app", "assets")),
        (os.path.join(ROOT, "app", "templates"), os.path.join("app", "templates")),
    ],
    hiddenimports=[],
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
    a.binaries,
    a.datas,
    [],
    name='设备监控工具',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    # 关闭 UPX：压缩过的单文件 exe 更容易被杀毒软件误判/损坏，
    # 也是 "Could not load PyInstaller's embedded PKG archive" 的常见诱因
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
