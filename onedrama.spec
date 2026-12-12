# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包定义。

## 为什么业务代码走 datas 而不是走 hiddenimports

`autodrama` 作为普通包被 Analysis 收进 pyz 时，在这台机器上稳定报
`invalid module named autodrama.core.zones`（项目路径含中文，PyInstaller 的
modulegraph 对该模块解析失败，其余模块反而正常）。试过 collect_submodules、
文件系统遍历 + hiddenimports、入口顶层显式 import，都没解决。

所以改成「把源码当数据目录塞进去，运行时用 sys.path 指过去」：
  - 稳定：绕开 modulegraph 的全部路径解析逻辑
  - 可排障：出问题时能直接打开 `_internal/autodrama/core/zones.py` 看真实代码
  - 可热修：改一行 py 不用重新打包

代价只是多 300KB 源码，值得。

## 为什么用 onedir 而不是 onefile

onefile 每次启动要把几十 MB 解包到临时目录（3~8 秒白屏），杀进程时还可能
残留临时目录。这个工作台是长期开着用的，onedir 启动快、排障直观。
"""

from pathlib import Path
import sys

ROOT = Path(SPECPATH).resolve()

datas = [
    (str(ROOT / "autodrama"), "autodrama"),
    (str(ROOT / "web"), "web"),
    (str(ROOT / "config"), "config"),
    (str(ROOT / "workflows"), "workflows"),
]

hiddenimports = [
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    "uvicorn.middleware.proxy_headers",
]

a = Analysis(
    [str(ROOT / "launcher.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["torch", "torchvision", "torchaudio", "transformers", "diffusers", "numpy", "scipy"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="ONEDRAMA",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="ONEDRAMA",
)
