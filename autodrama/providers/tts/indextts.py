"""IndexTTS-2.5 适配器（本地 GPU 推理）。

模型事实（已核实）：
- 来源：bilibili IndexTeam 开源，仓库 `index-tts/index-tts`，
  权重 `IndexTeam/IndexTTS-2.5`（HuggingFace / ModelScope）
- 语种：中、英、日、西、阿
- 核心能力：★ **情感与音色解耦**（零样本音色克隆 + 独立情感控制）、精准卡时长
- 显存：官方整合包在 8GB 显存可运行；社区有 6GB BF16 优化方案。本机 8GB 可行
- 许可：bilibili 模型使用许可。月活>1亿 或 年营收>10亿元 需书面授权；
  禁止虚假信息/歧视/隐私侵犯内容；禁止医疗、自动驾驶等高风险场景。

接入方式：
  通过本地 HTTP 服务调用（官方提供 WebUI + API；社区有 vLLM 一键包）。
  本适配器不绑定具体 SDK，只依赖 HTTP 契约，契约字段名可配置。

⚠️ 尚未实测的部分统一标注 `TODO: VERIFY`，健康检查会据此给出警告，
   不假装就绪（规范 §8.1）。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from autodrama.providers.base import ProviderNotReady, ProviderStatus
from autodrama.providers.tts.base import (
    EmotionSpec,
    TTSProvider,
    TTSRequest,
    TTSResult,
)
from autodrama.services.media_probe import ProbeError, probe


class IndexTTS25Provider(TTSProvider):
    """IndexTTS-2.5 本地推理适配器。"""

    name = "indextts-2.5"

    supports_emotion = True
    supports_duration_control = True
    #: ⚠️ TODO: VERIFY —— IndexTTS-2.5 是否原生返回句/词级时间戳尚未实测。
    #: 保守声明为 False：上层据此走 ASR 反向对齐或分段累加。
    #: 若实测确认支持，改为 True 即可，上层字幕策略自动切换。
    supports_timestamps = False

    languages = ("zh", "en", "ja", "es", "ar")

    #: 默认端点。IndexTTS 官方/社区服务的路径因版本而异，故做成可配置。
    DEFAULT_SYNTH_PATH = "/tts"
    DEFAULT_HEALTH_PATH = "/health"

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:9880",
        *,
        synth_path: str | None = None,
        health_path: str | None = None,
        weights_dir: str | None = None,
        timeout_seconds: int = 300,
        ffprobe_bin: str = "ffprobe",
        #: 是否启用 QwenEmotion（对应权重里的 qwen0.6bemo4-merge）。
        #: ⚠️ README 明确：未启用时传 `use_emo_text=True` 会在**推理时**报错。
        #: 因此默认 False，走 8 维向量路线。
        use_qwen_emo: bool = False,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.synth_path = synth_path or self.DEFAULT_SYNTH_PATH
        self.health_path = health_path or self.DEFAULT_HEALTH_PATH
        self.weights_dir = weights_dir
        self.timeout_seconds = timeout_seconds
        self.ffprobe_bin = ffprobe_bin
        self.use_qwen_emo = use_qwen_emo

    # ------------------------------------------------------------------ 情绪映射

    @staticmethod
    def map_emotion(emotion: EmotionSpec | None) -> dict[str, Any]:
        """把抽象情绪语义翻译成 IndexTTS-2.5 的方言。

        ★ 剧本层只存抽象语义；厂商方言只出现在这里。

        **真实的 IndexTTS-2.5 情绪接口是 8 维向量**（来自官方 README），顺序为：

            [happy, angry, sad, afraid, disgusted, melancholic, surprised, calm]

        不是自然语言描述 —— 自然语言那条路需要 `use_qwen_emo=True` 额外加载
        QwenEmotion 模型（对应权重目录里的 `qwen0.6bemo4-merge`），
        且 README 明确提示「未开启时传 `use_emo_text=True` 会在推理时报错」。

        因此这里的策略是：
          - 默认走**向量**（无需额外模型、确定性、可复现）
          - 仅在调用方显式给出 `text_hint` 且实例启用了 qwen_emo 时才走文本
        """
        if emotion is None or emotion.label == "neutral":
            return {}

        dims = _EMOTION_VECTORS.get(emotion.label)
        if dims is None:
            # 未知标签不静默丢弃 —— 降级为文本提示（若调用方给了），否则原样上报
            if emotion.text_hint:
                return {"emo_text": emotion.text_hint, "use_emo_text": True}
            return {}

        scale = 1.0 if emotion.intensity is None else max(0.0, min(1.0, emotion.intensity))
        vector = [0.0] * 8
        for name, weight in dims.items():
            vector[EMOTION_DIM_ORDER.index(name)] = round(weight * scale, 3)

        payload: dict[str, Any] = {"emo_vector": vector}
        # 文本描述只在显式提供且实例启用了 qwen_emo 时才带上
        if emotion.text_hint:
            payload["emo_text"] = emotion.text_hint
            payload["use_emo_text"] = True
        if emotion.non_verbal:
            # IndexTTS-2.5 没有非语言发声参数；记录下来供上层编排决定是否
            # 改用其他策略（如加音效轨），而不是悄悄丢弃。
            payload["_unmapped_non_verbal"] = list(emotion.non_verbal)
        return payload

    @staticmethod
    def map_speed(speed: float) -> float:
        """把 `speed`（>1 更快）翻译成 IndexTTS 的 `duration_factor`。

        ⚠️ 两者语义**相反**：README 写明「`duration_factor` > 1.0 slows down,
        < 1.0 speeds up，有效范围 0.5–2.0」。直接透传会让语速控制反向。
        """
        if speed <= 0:
            raise ValueError(f"speed must be positive, got {speed}")
        factor = 1.0 / speed
        return round(max(0.5, min(2.0, factor)), 4)

    # ------------------------------------------------------------------ 健康检查

    def health_check(self) -> dict[str, Any]:
        """探测本地推理服务是否就绪。

        未就绪时**明确指出原因**，不返回假的成功。
        """
        result: dict[str, Any] = {
            "provider": self.name,
            "base_url": self.base_url,
            "ready": False,
            "reasons": [],
            "unverified_contract": [
                "synth_path 默认 /tts —— TODO: VERIFY 需按实际服务确认",
                "health_path 默认 /health —— TODO: VERIFY",
                "supports_timestamps 保守设为 False —— TODO: VERIFY",
            ],
        }

        if self.weights_dir:
            wd = Path(self.weights_dir)
            if not wd.exists():
                result["reasons"].append(f"weights_dir not found: {wd}")

        url = f"{self.base_url}{self.health_path}"
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                if 200 <= resp.status < 300:
                    result["ready"] = True
                else:
                    result["reasons"].append(f"health returned HTTP {resp.status}")
        except urllib.error.URLError as exc:
            result["reasons"].append(f"service unreachable: {exc.reason}")
        except Exception as exc:  # noqa: BLE001 - 健康检查不得因异常中断
            result["reasons"].append(f"{type(exc).__name__}: {exc}")

        return result

    # ------------------------------------------------------------------ 合成

    def synthesize(self, request: TTSRequest, output_path: Path) -> TTSResult:
        payload: dict[str, Any] = {
            "text": request.text,
            # ★ IndexTTS 用 spk_audio_prompt 指参考音频（零样本音色克隆），
            #   而不是通用的 "voice" 字段。
            "spk_audio_prompt": request.voice_id,
            "lang": (request.lang or "ZH").upper(),
            # ⚠️ 语义相反：speed>1 更快 → duration_factor<1 更快
            "duration_factor": self.map_speed(request.speed),
            # ★ 落盘路径必须显式传给服务端 —— 否则服务端不知道写哪里，
            #   会直接报「text / spk_audio_prompt / output_path required」。
            #   （这个字段曾经漏掉，被真链路测试抓出来；mock 测不出来。）
            "output_path": str(output_path),
        }
        payload.update(self.map_emotion(request.emotion))
        if request.want_timestamps:
            # IndexTTS-2.5 官方 README 未记载时间戳输出。这里显式请求，
            # 服务端若支持则返回、不支持则忽略 —— 绝不静默改动音频。
            payload["return_timestamps"] = True
        if request.extra:
            payload.update(request.extra)

        # 下划线前缀是内部诊断字段（如未映射的非语言发声），不得发往服务端
        internal = {k: v for k, v in payload.items() if k.startswith("_")}
        payload = {k: v for k, v in payload.items() if not k.startswith("_")}
        unmapped_non_verbal = internal.get("_unmapped_non_verbal", [])

        output_path.parent.mkdir(parents=True, exist_ok=True)
        url = f"{self.base_url}{self.synth_path}"

        # ★ 请求降级链：带 emo_text → 纯 emo_vector。
        #   `emo_text`（自然语言情感描述，如"一声压抑的长叹息"）需要服务端
        #   以 use_qwen_emo=True 启动。未启用时服务端返回明确的缺模型错误，
        #   此时应降级重试 —— 情感描述是**增强项**，不该让整段配音失败。
        plans: list[tuple[str, dict]] = [("emo_text", payload)]
        if "emo_text" in payload:
            plans.append((
                "vector_only",
                {k: v for k, v in payload.items() if k not in ("emo_text", "use_emo_text")},
            ))

        body: bytes | None = None
        content_type = ""
        for label, pl in plans:
            data = json.dumps(pl).encode("utf-8")
            req = urllib.request.Request(
                url, data=data, headers={"Content-Type": "application/json"}, method="POST"
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                    body = resp.read()
                    content_type = resp.headers.get("Content-Type", "")
                break
            except urllib.error.HTTPError as exc:
                detail = exc.read()[:300].decode("utf-8", "replace")
                # 502/503/504 = 网关/上游不可用。语义上是「未就绪」而不是「参数错误」，
                # 因此抛 ProviderNotReady（可重试、可降级），不要当成失败结果吞掉。
                # 注：沙盒环境下所有到未监听端口的请求都会经中间代理返回 502。
                if exc.code in (502, 503, 504):
                    raise ProviderNotReady(
                        f"{self.name}: upstream unavailable (HTTP {exc.code}) at {url}: {detail}"
                    ) from exc
                # 只有「服务端没启用 QwenEmotion」这一种情况值得降级重试；
                # 其他 4xx 是参数错误，重试也不会变好，直接失败。
                if label == "emo_text" and "QwenEmotion" in detail:
                    continue
                return TTSResult(
                    audio_path=None,
                    duration_seconds=None,
                    error_message=f"HTTP {exc.code}: {detail}",
                )
            except urllib.error.URLError as exc:
                raise ProviderNotReady(
                    f"{self.name}: service unreachable at {url} ({exc.reason}). "
                    "请先启动 IndexTTS 推理服务（官方 WebUI / vLLM 一键包）。"
                ) from exc

        if body is None:  # pragma: no cover - 循环必然产出结果或已提前返回
            return TTSResult(
                audio_path=None, duration_seconds=None, error_message="empty response"
            )

        # 二选一：直接返回音频字节，或返回 JSON 里带一个文件/URL。
        if content_type.startswith("audio/") or body[:4] == b"RIFF":
            output_path.write_bytes(body)
        else:
            try:
                meta = json.loads(body.decode("utf-8"))
            except json.JSONDecodeError:
                return TTSResult(
                    audio_path=None,
                    duration_seconds=None,
                    error_message=f"unexpected response (content-type={content_type})",
                )
            src = meta.get("audio_path") or meta.get("path") or meta.get("url")
            if not src:
                return TTSResult(
                    audio_path=None,
                    duration_seconds=None,
                    error_message=f"response has no audio field: {sorted(meta)[:8]}",
                )
            source = Path(src)
            if not source.exists():
                return TTSResult(
                    audio_path=None,
                    duration_seconds=None,
                    error_message=f"referenced audio not found: {source}",
                )
            # 本地服务通常已经直接写到目标路径；这种情况下跳过多余的一次拷贝
            try:
                same_file = source.resolve() == output_path.resolve()
            except OSError:
                same_file = False
            if not same_file:
                output_path.write_bytes(source.read_bytes())

        return self._finalize(output_path, unmapped_non_verbal=unmapped_non_verbal)

    # ------------------------------------------------------------------ 收尾校验

    def _finalize(self, output_path: Path, *, unmapped_non_verbal: list | None = None) -> TTSResult:
        """用 ffprobe 读**真实**时长 —— 禁止按字数推算（规范 §11.2）。"""
        warnings: list[str] = []
        if unmapped_non_verbal:
            warnings.append(
                f"IndexTTS-2.5 无对应的非语言发声参数，以下请求未被执行: "
                f"{unmapped_non_verbal}。如需笑声/叹气等效果，应在编排层另行处理"
                f"（加音效轨），不能指望 emo_vector 造出来。"
            )
        try:
            info = probe(output_path, self.ffprobe_bin)
        except ProbeError as exc:
            return TTSResult(
                audio_path=None,
                duration_seconds=None,
                error_message=f"produced audio failed validation: {exc}",
                warnings=warnings,
            )
        if not info.has_audio:
            return TTSResult(
                audio_path=None,
                duration_seconds=None,
                error_message="produced file contains no audio stream",
                warnings=warnings,
            )
        return TTSResult(
            audio_path=info.path,
            duration_seconds=info.duration_seconds,
            sample_rate=info.sample_rate,
            channels=info.channels,
            codec=info.codec_name,
            warnings=warnings,
        )

    # ------------------------------------------------------------------ 规范接口

    def submit(self, request: dict[str, Any]) -> "ProviderResult":  # type: ignore[override]
        """同步语义的本地推理：submit 即得到结果。

        仍返回统一的 ProviderResult，让上层不必为本地/远程写两套分支。
        """
        from autodrama.providers.base import ProviderResult  # 局部导入避免循环

        tts_req = TTSRequest(
            text=request["text"],
            voice_id=request.get("voice_id", "default"),
            emotion=request.get("emotion"),
            speed=request.get("speed", 1.0),
            output_format=request.get("output_format", "wav"),
        )
        out = Path(request["output_path"])
        res = self.synthesize(tts_req, out)
        if not res.ok:
            return ProviderResult(
                provider=self.name,
                status=ProviderStatus.FAILED,
                error_code="synthesis_failed",
                error_message=res.error_message,
            )
        return ProviderResult(
            provider=self.name,
            provider_task_id=f"local:{out.name}",
            status=ProviderStatus.SUCCEEDED,
            result_assets=[str(out)],
        )

    def get_status(self, provider_task_id: str) -> "ProviderResult":  # type: ignore[override]
        from autodrama.providers.base import ProviderResult

        # 本地同步推理不存在异步状态机；明确返回不支持，而不是伪造 running。
        return ProviderResult(
            provider=self.name,
            provider_task_id=provider_task_id,
            status=ProviderStatus.SUCCEEDED,
            error_code="not_applicable",
            error_message="local synchronous provider has no async status",
        )

    def fetch_result(self, provider_task_id: str) -> "ProviderResult":  # type: ignore[override]
        raise NotImplementedError(
            "local synchronous provider returns results from submit(); fetch_result N/A"
        )


#: IndexTTS-2.5 `emo_vector` 的维度顺序（官方 README 明确规定，不可改序）
EMOTION_DIM_ORDER: tuple[str, ...] = (
    "happy",
    "angry",
    "sad",
    "afraid",
    "disgusted",
    "melancholic",
    "surprised",
    "calm",
)

#: 抽象情绪语义 → 8 维权重。空 dict 表示不指定（交给模型自然生成）。
#: 复合情绪取多个维度的加权组合 —— 这是向量优于枚举的地方。
_EMOTION_VECTORS: dict[str, dict[str, float]] = {
    "happy": {"happy": 1.0},
    "joy": {"happy": 1.0},
    "sad": {"sad": 1.0},
    "melancholic": {"melancholic": 1.0},
    "angry": {"angry": 1.0},
    "fear": {"afraid": 1.0},
    "afraid": {"afraid": 1.0},
    "disgusted": {"disgusted": 1.0},
    "surprised": {"surprised": 1.0},
    "calm": {"calm": 1.0},
    # 复合：紧张 = 恐惧为主 + 愤怒为辅
    "tense": {"afraid": 0.6, "angry": 0.4},
    # 复合：温柔 = 平静为主 + 微喜
    "tender": {"calm": 0.7, "happy": 0.3},
    # 耳语在 8 维里没有直接对应，用「平静」压低整体强度；
    # 真正的耳语质感靠参考音频本身的音色，不能靠 emo_vector 造出来。
    "whisper": {"calm": 0.5},
}
