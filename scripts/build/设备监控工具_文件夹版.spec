# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置（GUI 文件夹版 / onedir）。

用途：单文件版（onefile）在部分电脑上启动时报
    "Could not load PyInstaller's embedded PKG archive ..."
这是 onefile 启动器「先把自身解压到 %TEMP%\\_MEIxxxx 再运行」被拦截导致的
（杀毒软件/EDR 隔离、%TEMP% 不可写、临时目录被清理、从压缩包或网络盘直接运行等）。

文件夹版不做任何解包：依赖与资源平铺在 exe 同级目录，双击即运行，
从根本上避开上面这类问题。代价是分发时要整个文件夹一起拷贝。

用法（在项目根目录执行）：
    pyinstaller --noconfirm --clean scripts/build/设备监控工具_文件夹版.spec
产物：
    dist/设备监控工具_文件夹版/设备监控工具.exe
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

# exclude_binaries=True：二进制依赖交给 COLLECT 平铺到目录里，不再塞进 exe
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='设备监控工具',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='设备监控工具_文件夹版',
)
