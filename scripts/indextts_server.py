"""IndexTTS-2.5 本地推理服务（HTTP 包装）。

## 为什么要起服务而不是直接 import

两个 venv 是隔离的：`autodrama` 用 3.11/3.13 跑业务，`index-tts` 那套装了
torch + CUDA（8 GB）。让业务侧直接 import 会污染依赖，也违背 provider 抽象。

所以用 HTTP 包装：模型常驻内存（避免每次都花 60 秒加载），
业务侧通过 `IndexTTS25Provider` 调用，与远端 provider 走同一套接口。

## 运行（工作目录必须 ASCII —— wetext/kaldifst 不支持中文路径）

    cd /c/idx-tts && ./.venv/Scripts/python.exe <本脚本>

## 接口

    GET  /health  → {ready, weights, device}
    POST /tts     → {ok, path, duration, sample_rate, error}
                    body: {text, spk_audio_prompt, lang, emo_vector, duration_factor, output_path}
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import traceback
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

#: ★ 代码目录必须是**真 ASCII 路径**。
#   `C:/idx-tts` 是指向 `D:\编程\ONEDRAMA\repos\index-tts` 的 junction ——
#   实测 junction 会被 Python 解析回真实路径，导致 wetext 又拿到中文路径。
#   所以把代码复制一份到 C:/idx-aux/index-tts-code 直接跑（代码仅 24 MB）。
# ★ 2026-10-19 统一挪到 D 盘：aux 组件固定 D:/ai-drama-aux（纯 ASCII，
#   因为 kaldifst 不认中文路径）；权重直连真实目录，不再走 junction。
_AUX = Path(os.environ.get("IDX_AUX", "D:/ai-drama-aux"))
_CODE_ASCII = _AUX / "index-tts-code"
REPO = _CODE_ASCII if _CODE_ASCII.exists() else Path("D:/编程/ONEDRAMA/repos/index-tts")
WEIGHTS = Path(os.environ.get("IDX_WEIGHTS", "D:/整合包/INDEXTTS-2.5"))
HOST = "127.0.0.1"
PORT = int(os.environ.get("IDX_PORT", "9880"))

sys.path.insert(0, str(REPO))
os.chdir(REPO)  # ★ 必须在 import 之前切到 ASCII 工作目录

# ★★ 关键修复：wetext → kaldifst（C++）不支持**非 ASCII 路径**。
# venv 装在 `D:\编程\ONEDRAMA\...` 下（含中文），即使工作目录是 ASCII，
# Python 仍会把包解析回真实路径，导致：
#     [E] Error opening input stream '...\wetext\fsts\traditional_to_simple.fst'
# 而文件其实是存在的。
# 解法：把 wetext 包复制一份到 ASCII 路径（C:/idx-aux/wetext），
#       并**前置到 sys.path**，让它从这个副本加载。
_ASCII_AUX = _AUX
if (_ASCII_AUX / "wetext").exists():
    sys.path.insert(0, str(_ASCII_AUX))
    print(f"[server] wetext 从 ASCII 副本加载: {_ASCII_AUX / 'wetext'}", flush=True)
else:
    print(
        f"[server] ⚠️ 未找到 {_ASCII_AUX / 'wetext'}，"
        "若模型加载报 kaldi-io 错误，请先复制 wetext 到 ASCII 路径",
        flush=True,
    )

_TTS = None
_LOAD_ERROR = ""
#: GPU 推理不能并发，串行化
_LOCK = threading.Lock()


def load_model() -> None:
    global _TTS, _LOAD_ERROR
    print(f"[server] 加载模型 ... weights={WEIGHTS}", flush=True)
    t0 = time.time()
    try:
        from indextts.infer_v2_5 import IndexTTS2

        # ★ 启用 QwenEmotion：支持自然语言情感描述（emo_text），如
        #   "一声压抑的长叹息"。这是 emo_vector 8 维给不出的表现力 ——
        #   非语言重音（叹息/倒吸气/冷笑）完全靠它。
        #   模型 qwen0.6bemo4-merge 已在权重目录，本地加载；失败则降级。
        # ★★ 2026-11-11 实测：本机 8GB 显存 + 24GB 页面文件，QwenEmotion
        #   （Qwen0.6B，device_map="auto" 会抢 GPU 显存）加载时直接抛
        #   OSError 1455 页面文件太小，随后 GPT 权重 mmap 载入时段错误退出。
        #   所以默认关闭；需要 emo_text 时用 IDX_QWEN_EMO=1 显式开启，
        #   并确保页面文件 >= 48GB。
        import os as _os

        # ★ 2026-11-11 最终结论：默认关闭 QwenEmotion。
        #   实测 Qwen0.6B（即便放 CPU）会让随后 Wav2Vec2BertModel.from_pretrained
        #   在 _load_state_dict_into_meta_model 里触发 access violation 段错误。
        #   情绪引导改用 emo_vector（8 维权重，服务端已支持，零内存零显存开销，
        #   且比 LLM 猜情绪更可控）。
        want_qwen_emo = _os.environ.get("IDX_QWEN_EMO", "0") != "0"
        # ★ use_cuda_kernel：本机无 CUDA Toolkit / nvcc，BigVGAN 融合核编译必然失败；
        #   而编译失败后 torch 回退路径在本机多次引发 access violation 段错误。
        #   显式 False，跳过编译与加载。
        use_cuda_kernel = _os.environ.get("IDX_CUDA_KERNEL", "0") != "0"
        try:
            _TTS = IndexTTS2(
                cfg_path=str(WEIGHTS / "config.yaml"),
                model_dir=str(WEIGHTS),
                use_bf16=True,
                use_qwen_emo=want_qwen_emo,
                use_cuda_kernel=use_cuda_kernel,
            )
        except Exception as exc:  # noqa: BLE001
            # 显存不足时不要整个服务起不来 —— 退回纯 emo_vector 模式
            print(f"[server] QwenEmotion 启用失败（{type(exc).__name__}: {exc}），"
                  f"降级为 emo_vector 模式", flush=True)
            _TTS = IndexTTS2(
                cfg_path=str(WEIGHTS / "config.yaml"),
                model_dir=str(WEIGHTS),
                use_bf16=True,
                use_qwen_emo=False,
                use_cuda_kernel=use_cuda_kernel,
            )
        print(f"[server] 模型就绪，用时 {time.time() - t0:.1f}s", flush=True)
    except Exception as exc:  # noqa: BLE001
        _LOAD_ERROR = f"{type(exc).__name__}: {exc}"
        print(f"[server] 模型加载失败: {_LOAD_ERROR}", flush=True)
        traceback.print_exc()


def probe_wav(path: Path) -> tuple[float, int, int]:
    with wave.open(str(path), "rb") as w:
        return w.getnframes() / w.getframerate(), w.getframerate(), w.getnchannels()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/") == "/health":
            self._json(
                200,
                {
                    "ready": _TTS is not None,
                    "weights": str(WEIGHTS),
                    "load_error": _LOAD_ERROR,
                    "cuda": _cuda_info(),
                },
            )
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path.rstrip("/") != "/tts":
            self._json(404, {"error": "not found"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            self._json(400, {"ok": False, "error": f"bad request: {exc}"})
            return

        if _TTS is None:
            self._json(503, {"ok": False, "error": f"model not ready: {_LOAD_ERROR}"})
            return

        text = (req.get("text") or "").strip()
        spk = req.get("spk_audio_prompt")
        out = req.get("output_path")
        if not text or not spk or not out:
            self._json(400, {"ok": False, "error": "text / spk_audio_prompt / output_path required"})
            return
        if not Path(spk).exists():
            self._json(400, {"ok": False, "error": f"reference audio not found: {spk}"})
            return

        out_path = Path(out)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        kwargs: dict = {
            "spk_audio_prompt": str(spk),
            "text": text,
            "lang": (req.get("lang") or "ZH").upper(),
            "output_path": str(out_path),
        }
        if req.get("emo_vector"):
            kwargs["emo_vector"] = list(req["emo_vector"])
        if req.get("emo_text"):
            kwargs["emo_text"] = req["emo_text"]
            kwargs["use_emo_text"] = bool(req.get("use_emo_text", True))
        if req.get("duration_factor"):
            kwargs["duration_factor"] = float(req["duration_factor"])

        # ★ 2026-12-04: 情感参考音频与韵律参数透传（五组音色/情感对比需要）
        #   emo_audio_prompt 与 emo_vector 互斥：infer_v2_5 一旦收到 emo_vector
        #   会强制把 emo_audio_prompt 置 None，二者不要同时传。
        if req.get("emo_audio_prompt"):
            kwargs["emo_audio_prompt"] = str(req["emo_audio_prompt"])
        if req.get("emo_alpha") is not None:
            kwargs["emo_alpha"] = float(req["emo_alpha"])
        if req.get("interval_silence") is not None:
            kwargs["interval_silence"] = int(req["interval_silence"])
        # 参考段长度 / 内部切块长度由 infer 在函数体内实时读环境变量，故此处写入即生效。
        # 注意：spk 条件缓存只按「音频路径」判定，同文件换 ref_seconds 不会重算，
        # 需要不同长度请用不同文件名的副本。
        if req.get("ref_seconds") is not None:
            os.environ["IDX_REF_SECONDS"] = str(float(req["ref_seconds"]))
        if req.get("chunk_chars") is not None:
            os.environ["IDX_CHUNK_CHARS"] = str(int(req["chunk_chars"]))

        t0 = time.time()
        try:
            with _LOCK:
                _TTS.infer(**kwargs)
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            return

        if not out_path.exists():
            self._json(500, {"ok": False, "error": "inference returned but no file produced"})
            return

        try:
            dur, sr, ch = probe_wav(out_path)
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"ok": False, "error": f"produced file unreadable: {exc}"})
            return

        self._json(
            200,
            {
                "ok": True,
                "path": str(out_path),
                "duration": round(dur, 4),
                "sample_rate": sr,
                "channels": ch,
                "elapsed": round(time.time() - t0, 2),
            },
        )

    def log_message(self, fmt: str, *args) -> None:
        print(f"[server] {fmt % args}", flush=True)


def _cuda_info() -> dict:
    try:
        import torch

        return {
            "available": torch.cuda.is_available(),
            "device": torch.cuda.get_device_name(0) if torch.cuda.is_available() else None,
            "vram_gb": round(torch.cuda.get_device_properties(0).total_memory / 1e9, 2)
            if torch.cuda.is_available()
            else None,
        }
    except Exception:  # noqa: BLE001
        return {"available": False}


def main() -> int:
    load_model()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"[server] 监听 http://{HOST}:{PORT}  (GET /health · POST /tts)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("[server] 停止", flush=True)
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
