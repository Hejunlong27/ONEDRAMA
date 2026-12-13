"""项目路径集中配置。

## 为什么需要这个文件

路径原先散落在十几个脚本里，一挪目录就得全改、还容易漏。
2026-10-19 把产物从 C 盘挪到 D 盘时，这个问题的代价直接显形 ——
所以收敛到这一处。

## 两条硬约束（都是实测出来的）

1. **输出产物可以放中文路径。**
   实测 `D:/项目资料/ai解说漫/output/` 下渲染正常（质量门 8/8）。
   ffmpeg / torch 都是用 UTF-8 处理路径的。

2. **TTS 依赖组件必须放纯 ASCII 路径。**
   `wetext` 底层的 `kaldifst` 是 C++ 实现，不认非 ASCII 路径 ——
   中文路径下它会报「Error opening input stream」，而且 Python 进程本身
   （含 venv、工作目录）**不受影响**，只有那个 C++ 库读文件时才炸。

   所以 `AUX_DIR` 固定为 `D:/ai-drama-aux`，**不要**把它挪进中文目录。
"""

from __future__ import annotations

import os
from pathlib import Path

#: 平台判断只在这里做一次。下面所有默认值都按「Linux 部署优先」给 posix 值，
#: Windows 保留历史默认 —— 换机器只改环境变量，代码不分支。
_IS_WINDOWS = os.name == "nt"


def _default(env: str, *, win: str, posix: str) -> Path:
    """环境变量优先；没设就按平台给默认。"""
    value = os.environ.get(env)
    if value:
        return Path(value)
    return Path(win if _IS_WINDOWS else posix)


#: TTS 依赖组件（wetext 包 + index-tts 代码副本 + 参考音频）。
#: ⚠️ **必须是纯 ASCII 路径** —— 见模块头部第 2 条。
AUX_DIR = _default("IDX_AUX", win="D:/ai-drama-aux", posix="/opt/onedrama/aux")

#: 所有成片与产物的根目录。
OUTPUT_ROOT = _default(
    "IDX_OUTPUT", win="D:/项目资料/ai解说漫/output", posix="/data/onedrama/output"
)

#: IndexTTS 权重目录（直接指真实路径，不再走 junction）
WEIGHTS_DIR = _default(
    "IDX_WEIGHTS", win="D:/整合包/INDEXTTS-2.5", posix="/data/models/indextts-2.5"
)

#: 默认旁白音色参考音频
REF_AUDIO = AUX_DIR / "ref4.wav"

#: IndexTTS 推理服务地址
TTS_URL = os.environ.get("IDX_TTS_URL", "http://127.0.0.1:9880")

#: 默认输出目录名（可用 IDX_WORK 覆盖为绝对路径）
DEFAULT_WORK_NAME = "shot7"


def work_dir(name: str | None = None) -> Path:
    """取某个成片的工作目录。

    优先级：`IDX_WORK` 环境变量 > `OUTPUT_ROOT/<name>` > `OUTPUT_ROOT/shot7`。
    """
    env = os.environ.get("IDX_WORK")
    if env:
        return Path(env)
    return OUTPUT_ROOT / (name or DEFAULT_WORK_NAME)


def ensure_output_root() -> Path:
    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
    return OUTPUT_ROOT
