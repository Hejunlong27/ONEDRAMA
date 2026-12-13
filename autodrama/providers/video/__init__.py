"""视频能力出口。

两条后端并存，语义一致（都吃 `VideoRequest`、都吐 `ProviderResult`）：

- `ComfyVideoProvider`：ComfyUI 多实例池，支持跨机调度与失败转移。
- `TelaProvider`：本机 tela 原生引擎（CLI 子进程），同规格实测快 1.75 倍，
  显存随进程退出归还。

选择由 `services.production._video_backend_name()` 决定（`video_backend` 选项，
默认 `auto` = tela 就绪则用 tela）。
"""

from autodrama.providers.video.comfy_video import (
    ComfyVideoProvider,
    ComfyUnreachable,
    VideoProviderError,
    VideoRequest,
    VideoWorkflow,
    decode_task_id,
    encode_task_id,
)
from autodrama.providers.video.tela import (
    TELA_DEFAULTS,
    TelaError,
    TelaNotReady,
    TelaProvider,
    parse_perf,
    round_up_frames,
)

__all__ = [
    "ComfyVideoProvider",
    "ComfyUnreachable",
    "TELA_DEFAULTS",
    "TelaError",
    "TelaNotReady",
    "TelaProvider",
    "VideoProviderError",
    "VideoRequest",
    "VideoWorkflow",
    "decode_task_id",
    "encode_task_id",
    "parse_perf",
    "round_up_frames",
]
