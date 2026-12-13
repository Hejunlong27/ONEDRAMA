"""音乐生成能力出口（统一走 ComfyUI）。"""

from autodrama.providers.music.comfy_music import (
    AUDIO_EXTENSIONS,
    MUSIC_WORKFLOW_DIR,
    BgmResult,
    ComfyMusicProvider,
    MusicError,
)

__all__ = [
    "AUDIO_EXTENSIONS",
    "MUSIC_WORKFLOW_DIR",
    "BgmResult",
    "ComfyMusicProvider",
    "MusicError",
]
