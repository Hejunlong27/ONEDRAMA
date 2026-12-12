"""IndexTTS-2.5 适配器单测。

分三层：
  1. 情绪语义 → 厂商方言的映射（纯函数，无 IO）
  2. 未就绪行为（必须明确报错，不能假装成功）
  3. ★ 端到端：起一个本地 HTTP 服务返回真实 WAV 字节，
     验证「合成 → ffprobe 读真实时长」整条链路可用
"""

from __future__ import annotations

import http.server
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from autodrama.providers.base import ProviderNotReady
from autodrama.providers.tts.base import EmotionSpec, TTSRequest
from autodrama.providers.tts.indextts import EMOTION_DIM_ORDER, IndexTTS25Provider

FFMPEG = "ffmpeg"
requires_ffmpeg = pytest.mark.skipif(
    shutil.which(FFMPEG) is None, reason="ffmpeg not installed"
)


# --------------------------------------------------------------------- 1. 情绪映射
#
# ★ 契约来源：IndexTTS-2.5 官方 README 明确写的是 8 维向量
#   [happy, angry, sad, afraid, disgusted, melancholic, surprised, calm]，
#   不是自然语言。这些测试把该契约固化下来。


def test_neutral_emotion_produces_no_overrides():
    assert IndexTTS25Provider.map_emotion(None) == {}
    assert IndexTTS25Provider.map_emotion(EmotionSpec(label="neutral")) == {}


def test_emotion_dim_order_matches_official_contract():
    assert EMOTION_DIM_ORDER == (
        "happy", "angry", "sad", "afraid",
        "disgusted", "melancholic", "surprised", "calm",
    ), "维度顺序与官方 README 不一致会导致情绪整体错位"


def test_emotion_maps_to_eight_dim_vector():
    out = IndexTTS25Provider.map_emotion(EmotionSpec(label="fear"))
    assert "emo_vector" in out
    vec = out["emo_vector"]
    assert len(vec) == 8
    assert vec[EMOTION_DIM_ORDER.index("afraid")] == 1.0
    assert sum(vec) == 1.0


def test_intensity_scales_the_vector():
    out = IndexTTS25Provider.map_emotion(EmotionSpec(label="angry", intensity=0.5))
    idx = EMOTION_DIM_ORDER.index("angry")
    assert out["emo_vector"][idx] == pytest.approx(0.5)


def test_intensity_is_clamped_to_unit_range():
    hi = IndexTTS25Provider.map_emotion(EmotionSpec(label="joy", intensity=5.0))
    assert hi["emo_vector"][EMOTION_DIM_ORDER.index("happy")] == 1.0
    lo = IndexTTS25Provider.map_emotion(EmotionSpec(label="joy", intensity=-3.0))
    assert lo["emo_vector"][EMOTION_DIM_ORDER.index("happy")] == 0.0


def test_compound_emotion_uses_multiple_dimensions():
    """向量优于枚举的地方：可以表达复合情绪。"""
    out = IndexTTS25Provider.map_emotion(EmotionSpec(label="tense"))
    vec = out["emo_vector"]
    assert vec[EMOTION_DIM_ORDER.index("afraid")] > 0
    assert vec[EMOTION_DIM_ORDER.index("angry")] > 0


def test_unknown_label_with_hint_falls_back_to_text():
    out = IndexTTS25Provider.map_emotion(
        EmotionSpec(label="some_unknown_label", text_hint="压抑着哭腔的低语")
    )
    assert out["use_emo_text"] is True
    assert out["emo_text"] == "压抑着哭腔的低语"


def test_unknown_label_without_hint_yields_nothing_rather_than_guessing():
    assert IndexTTS25Provider.map_emotion(EmotionSpec(label="some_unknown_label")) == {}


def test_text_hint_rides_alongside_vector():
    out = IndexTTS25Provider.map_emotion(
        EmotionSpec(label="fear", text_hint="压抑着哭腔的低语")
    )
    assert "emo_vector" in out
    assert out["emo_text"] == "压抑着哭腔的低语"
    assert out["use_emo_text"] is True


def test_non_verbal_is_reported_as_unmapped_not_silently_dropped():
    """★ IndexTTS-2.5 没有非语言发声参数。必须如实上报，不能悄悄丢掉。"""
    out = IndexTTS25Provider.map_emotion(
        EmotionSpec(label="sad", non_verbal=("sigh", "breath"))
    )
    assert out["_unmapped_non_verbal"] == ["sigh", "breath"]


def test_unmapped_non_verbal_is_stripped_before_sending(tmp_path: Path):
    """内部诊断字段（下划线前缀）不得发往服务端。"""
    import http.server
    import json as _json
    import threading

    captured: dict = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok")

        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length", "0"))
            captured.update(_json.loads(self.rfile.read(n).decode("utf-8")))
            self.send_response(500); self.end_headers()

        def log_message(self, *a):
            return

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        prov = IndexTTS25Provider(base_url=f"http://127.0.0.1:{srv.server_address[1]}")
        prov.synthesize(
            TTSRequest(text="x", voice_id="v",
                       emotion=EmotionSpec(label="sad", non_verbal=("sigh",))),
            tmp_path / "o.wav",
        )
    finally:
        srv.shutdown(); srv.server_close()

    assert "_unmapped_non_verbal" not in captured
    assert "emo_vector" in captured


def test_payload_carries_all_fields_the_server_requires(tmp_path: Path):
    """★ 回归测试：曾经漏传 output_path，被真链路（HTTP 服务）抓出来。

    真实服务要求 text / spk_audio_prompt / output_path 三者齐全，
    缺任何一个都返回 400。mock 服务不校验字段，所以必须单独钉住。
    """
    import http.server
    import json as _json
    import threading

    captured: dict = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok")

        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length", "0"))
            captured.update(_json.loads(self.rfile.read(n).decode("utf-8")))
            self.send_response(500); self.end_headers()

        def log_message(self, *a):
            return

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    out = tmp_path / "o.wav"
    try:
        prov = IndexTTS25Provider(base_url=f"http://127.0.0.1:{srv.server_address[1]}")
        prov.synthesize(
            TTSRequest(text="测试文本", voice_id="C:/ref.wav", lang="zh"),
            out,
        )
    finally:
        srv.shutdown(); srv.server_close()

    assert captured.get("text") == "测试文本"
    assert captured.get("spk_audio_prompt") == "C:/ref.wav"
    assert captured.get("output_path") == str(out)
    assert captured.get("lang") == "ZH"


def test_lang_is_uppercased_for_the_service(tmp_path: Path):
    """服务端按大写语种码匹配（ZH/EN/...），小写会导致识别失败。"""
    import http.server
    import json as _json
    import threading

    captured: dict = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok")

        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length", "0"))
            captured.update(_json.loads(self.rfile.read(n).decode("utf-8")))
            self.send_response(500); self.end_headers()

        def log_message(self, *a):
            return

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        prov = IndexTTS25Provider(base_url=f"http://127.0.0.1:{srv.server_address[1]}")
        prov.synthesize(TTSRequest(text="x", voice_id="v", lang="en"), tmp_path / "o.wav")
    finally:
        srv.shutdown(); srv.server_close()

    assert captured.get("lang") == "EN"


# --------------------------------------------------------------------- 1b. 语速映射


def test_speed_maps_to_duration_factor_with_inverted_semantics():
    """★ 语义相反：speed>1 更快 → duration_factor<1 更快。直接透传会让语速反向。"""
    assert IndexTTS25Provider.map_speed(1.0) == pytest.approx(1.0)
    assert IndexTTS25Provider.map_speed(2.0) == pytest.approx(0.5)
    assert IndexTTS25Provider.map_speed(0.5) == pytest.approx(2.0)


def test_duration_factor_is_clamped_to_official_range():
    assert IndexTTS25Provider.map_speed(10.0) == 0.5
    assert IndexTTS25Provider.map_speed(0.01) == 2.0


def test_non_positive_speed_is_rejected():
    with pytest.raises(ValueError, match="positive"):
        IndexTTS25Provider.map_speed(0.0)


# --------------------------------------------------------------------- 2. 能力声明与未就绪


def test_capability_declaration_is_honest_about_timestamps():
    caps = IndexTTS25Provider().probe_capabilities()
    assert caps["supports_emotion"] is True
    assert caps["supports_duration_control"] is True
    # ⚠️ 未实测前保守声明 —— 上层据此走 ASR 对齐
    assert caps["supports_timestamps"] is False
    assert "zh" in caps["languages"] and "en" in caps["languages"]


def test_health_check_reports_not_ready_without_service():
    prov = IndexTTS25Provider(base_url="http://127.0.0.1:59999")
    report = prov.health_check()
    assert report["ready"] is False
    assert report["reasons"], "未就绪必须说明原因，不能只回一个 False"
    assert report["unverified_contract"], "必须主动暴露尚未验证的契约项"


def test_synthesize_raises_not_ready_when_service_down(tmp_path: Path):
    """服务不可达时必须抛 ProviderNotReady（可重试/可降级），
    不能返回一个空的成功结果。

    注：在沙盒环境中，到未监听端口的请求会经中间代理返回 HTTP 502，
    因此这里同时接受 upstream unavailable 与 service unreachable 两种措辞。
    """
    prov = IndexTTS25Provider(base_url="http://127.0.0.1:59998")
    req = TTSRequest(text="你好", voice_id="ref.wav")
    with pytest.raises(ProviderNotReady, match="unavailable|unreachable"):
        prov.synthesize(req, tmp_path / "out.wav")


# --------------------------------------------------------------------- 3. 端到端


class _WavHandler(http.server.BaseHTTPRequestHandler):
    wav_bytes = b""

    def do_GET(self):  # noqa: N802
        if self.path == "/health":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
        else:  # pragma: no cover
            self.send_response(404)
            self.end_headers()

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(length)
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.end_headers()
        self.wfile.write(_WavHandler.wav_bytes)

    def log_message(self, *args):  # 静音
        return


@pytest.fixture()
def fake_indextts(tmp_path: Path):
    """起一个假的 IndexTTS 服务，返回真实 WAV 字节。"""
    if shutil.which(FFMPEG) is None:
        pytest.skip("ffmpeg not installed")

    src = tmp_path / "sample.wav"
    subprocess.run(
        [
            FFMPEG, "-v", "error", "-y",
            "-f", "lavfi", "-i", "sine=frequency=330:duration=1.5",
            "-ar", "22050", "-ac", "1", str(src),
        ],
        check=True, capture_output=True, timeout=60,
    )
    _WavHandler.wav_bytes = src.read_bytes()

    server = http.server.HTTPServer(("127.0.0.1", 0), _WavHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


@requires_ffmpeg
def test_end_to_end_synthesis_reads_real_duration(fake_indextts: str, tmp_path: Path):
    prov = IndexTTS25Provider(base_url=fake_indextts)

    health = prov.health_check()
    assert health["ready"] is True

    out = tmp_path / "out.wav"
    result = prov.synthesize(
        TTSRequest(
            text="夜幕降临，主角终于抵达旧城区。",
            voice_id="ref_char_01.wav",
            emotion=EmotionSpec(label="tense", intensity=0.6),
        ),
        out,
    )

    assert result.ok, result.error_message
    assert out.exists()
    # ★ 时长来自 ffprobe 实测，不是按字数推算
    assert result.duration_seconds is not None
    assert 1.3 <= result.duration_seconds <= 1.7
    assert result.sample_rate == 22050
    assert result.channels == 1


@requires_ffmpeg
def test_synthesize_rejects_invalid_audio_body(fake_indextts: str, tmp_path: Path):
    prov = IndexTTS25Provider(base_url=fake_indextts)
    _WavHandler.wav_bytes = b"RIFFgarbage-not-a-real-wav"

    result = prov.synthesize(TTSRequest(text="x", voice_id="v"), tmp_path / "bad.wav")
    assert result.ok is False
    assert result.error_message is not None
    # 不合格产物必须被拦住（规范 §8.4：不得凭 success 就认定合格）
    assert "validation" in result.error_message or "video" in result.error_message


def test_submit_returns_unified_result(fake_indextts: str, tmp_path: Path):
    prov = IndexTTS25Provider(base_url=fake_indextts)
    res = prov.submit(
        {
            "text": "测试",
            "voice_id": "v",
            "emotion": EmotionSpec(label="joy"),
            "output_path": str(tmp_path / "s.wav"),
        }
    )
    assert res.ok
    assert res.provider == "indextts-2.5"
    assert res.result_assets
