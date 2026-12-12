"""音效合成与响度标准化。

## 为什么需要

诊断当前成片，音频侧有三个硬缺口：

| 项 | 现状 | 应有 |
|---|---|---|
| BGM | **完全没有** | 铺底，承载情绪 |
| 音效（SFX） | **完全没有** | 爆点有重音、转场有抓力 |
| 集成响度 | **−25.3 LUFS** | **−14 LUFS**（短视频平台标准） |

响度差 11 dB，加上没有任何音效打点 —— 听感就是"小、闷、平"。
这不是配音的问题，是**整条音频链路上没有任何音乐性内容**。

## 实现方式：用 FFmpeg 合成，不引入 numpy

DSP 用 `aevalsrc` / `anoisesrc` 等 FFmpeg 原生滤镜表达，好处：

* **零新增依赖** —— FFmpeg 项目里本来就有（渲染链路在用）。
  （此前用 numpy 实现过一版，但基础 venv 没有 numpy；为一个音效库引依赖不值）
* 单次调用合成整条音效轨，不必逐个生成临时文件再拼接
* 表达式即音色，调参数不用改结构

## ⚠️ 合成音效已被业务否掉（2026-10-19）

实测反馈：**whoosh 转场音"电音感"明显，低频 boom / 氛围床也有人工合成的痕迹**，
而本片底色是年代写实悬疑 —— 合成音色和它不搭。

结论：**不要用本模块的合成音效与氛围床**。纯正弦/噪声合成听起来就是"电子"，
这是方法本身的局限，调参救不回来。

保留代码是为了：① 记录试过什么、为什么不行；② 万一将来做赛博/科幻题材可复用。

**当前只启用一件事：`mix_into_video()` 的响度标准化** ——
它只是增益与压缩，不改变音色，实测把 −25.3 LUFS 拉到 −14.0 LUFS（+11.3 dB）。
音效与 BGM 走真人素材（BGM 生成提示词见 `docs/BGM_PROMPT_PACK.md`）。

---

音效清单（**默认不用**，见上）：

    boom        低频冲击        whoosh      快速掠过
    heartbeat   心跳            tick        秒针/计数
    riser       上行蓄势

**BGM 无法这样合成**（音乐性素材需要音源），需另找。
"""

from __future__ import annotations

import json
import subprocess
import wave
from dataclasses import dataclass, field
from pathlib import Path

#: 短视频平台标准集成响度
TARGET_LUFS = -14.0
#: 真峰值上限（平台一般要求 ≤ −1 dBTP）
TRUE_PEAK = -1.5

# ---------------------------------------------------------------------- 音色定义

#: 音效名 → FFmpeg lavfi 音源表达式。`t` 是当前时间，`random(0)` 是白噪声。
SFX_SOURCES: dict[str, str] = {
    # 低频冲击：44 Hz 正弦 + 快速衰减，叠加极短噪声瞬态当"撞击"
    "boom": (
        "aevalsrc='0.95*sin(2*PI*44*t)*exp(-3.2*t)"
        "+0.30*(2*random(0)-1)*exp(-75*t)':d=1.10:s=48000"
    ),
    # 快速掠过：粉噪声经高通+低通，包络先涨后落（倒钟形，像"嗖"而不是"啪"）
    "whoosh": (
        "anoisesrc=color=pink:amplitude=0.9:d=0.36:s=48000,"
        "highpass=f=380,lowpass=f=4800,"
        "afade=t=in:st=0:d=0.10:curve=squ,"
        "afade=t=out:st=0.16:d=0.20:curve=squ"
    ),
    # 心跳：两下低频脉冲（咚—咚）
    "heartbeat": (
        "aevalsrc='0.9*sin(2*PI*52*t)*(exp(-11*t)+0.72*exp(-13*max(t-0.30,0)))'"
        ":d=1.30:s=48000"
    ),
    # 秒针/计数：高频短促，穿透力强
    "tick": (
        "aevalsrc='0.8*sin(2*PI*2100*t)*exp(-62*t)"
        "+0.30*(2*random(0)-1)*exp(-95*t)':d=0.10:s=48000"
    ),
    # 上行蓄势：频率指数上升 + 噪声，音量渐强
    "riser": (
        "aevalsrc='0.55*sin(2*PI*(180*pow(7.5,t/1.5))*t)"
        "+0.16*(2*random(0)-1)':d=1.50:s=48000,"
        "afade=t=in:st=0:d=1.30:curve=exp"
    ),
}


@dataclass(slots=True)
class SfxEvent:
    """一个音效事件：在 `at` 秒处放 `kind`，相对音量 `gain`。"""

    at: float
    kind: str
    gain: float = 0.8

    def to_dict(self) -> dict:
        return {"at": round(self.at, 3), "kind": self.kind, "gain": self.gain}


@dataclass(slots=True)
class SfxPlan:
    events: list[SfxEvent] = field(default_factory=list)

    def add(self, at: float, kind: str, gain: float = 0.8) -> None:
        if kind in SFX_SOURCES:
            self.events.append(SfxEvent(at=max(0.0, round(at, 3)), kind=kind, gain=gain))

    def to_dict(self) -> dict:
        by_kind: dict[str, int] = {}
        for e in self.events:
            by_kind[e.kind] = by_kind.get(e.kind, 0) + 1
        return {"total": len(self.events), "by_kind": by_kind}


#: ★ 默认关闭。合成音效经业务实测被否（电音感），要启用必须显式打开。
SYNTH_SFX_ENABLED = False


def plan_from_shots(shots: list[dict]) -> SfxPlan:
    """按镜头节奏档位编排音效。

    ⚠️ **默认返回空计划** —— 合成音效已被否（见模块头部说明）。
       显式设 `SYNTH_SFX_ENABLED = True` 才会真的编排。

    Args:
        shots: [{"start": 秒, "duration": 秒, "pacing": hook|fast|normal|beat|hold}]

    重音设计（爽感来自**对比**，不是全程加料）：

        hook    whoosh 起 + boom 收 —— 切进来的同时给一记重音
        fast    whoosh（轻）—— 快切只要"掠"，加低频反而吵
        beat    heartbeat（极轻）—— 留白处托情绪
        hold    下一镜是 hook 则 riser 推上去，否则 heartbeat
        normal  不加 —— **全程加满等于没有重音**
    """
    plan = SfxPlan()
    if not SYNTH_SFX_ENABLED:
        return plan
    n = len(shots)
    for i, s in enumerate(shots):
        st = float(s.get("start", 0.0))
        dur = float(s.get("duration", 0.0))
        pacing = str(s.get("pacing", "normal"))
        nxt = str(shots[i + 1].get("pacing", "")) if i + 1 < n else ""

        if pacing == "hook":
            plan.add(st, "whoosh", 0.55)
            plan.add(st + 0.06, "boom", 0.90)
        elif pacing == "fast":
            plan.add(st, "whoosh", 0.42)
        elif pacing == "beat":
            plan.add(st + 0.10, "heartbeat", 0.30)
        elif pacing == "hold":
            if nxt == "hook" and dur > 1.0:
                plan.add(max(st, st + dur - 1.5), "riser", 0.34)
            else:
                plan.add(st + 0.12, "heartbeat", 0.26)
    return plan


# ---------------------------------------------------------------------- 合成


def render_sfx_track(
    plan: SfxPlan,
    total_seconds: float,
    out_path: str | Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
) -> dict:
    """把音效事件合成为一条与成片等长的单声道轨道（单次 FFmpeg 调用）。

    每个事件一个 lavfi 输入，各自 `adelay` 到目标时刻再 `volume`，
    最后 `amix` 合成 —— 不必逐个生成临时文件再拼接。
    """
    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    total = max(0.1, total_seconds)

    if not plan.events:
        # 没有事件也产出静音轨，让混音链路结构保持一致
        subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", f"anullsrc=r=48000:cl=mono:d={total:.3f}",
             "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le", str(p)],
            capture_output=True, timeout=600,
        )
        return {"ok": p.exists(), "events": 0, "output": str(p), "error": ""}

    cmd = [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y"]
    for e in plan.events:
        cmd += ["-f", "lavfi", "-i", SFX_SOURCES[e.kind]]

    chains: list[str] = []
    labels: list[str] = []
    for i, e in enumerate(plan.events):
        delay_ms = int(round(e.at * 1000))
        chains.append(f"[{i}:a]adelay={delay_ms},volume={e.gain:.3f}[s{i}]")
        labels.append(f"[s{i}]")
    chains.append(
        f"{''.join(labels)}amix=inputs={len(labels)}:normalize=0"
        f":dropout_transition=0[out]"
    )
    cmd += [
        "-filter_complex", ";".join(chains),
        "-map", "[out]", "-t", f"{total:.3f}",
        "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le",
        str(p),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    ok = proc.returncode == 0 and p.exists()
    return {
        "ok": ok, "events": len(plan.events), "output": str(p),
        "error": "" if ok else (proc.stderr or "")[-400:],
    }


def probe_loudness(path: str | Path, ffmpeg_bin: str = "ffmpeg") -> dict:
    """读集成响度 / 动态范围 / 峰值。"""
    proc = subprocess.run(
        [ffmpeg_bin, "-hide_banner", "-i", str(path), "-af", "ebur128", "-f", "null", "-"],
        capture_output=True, text=True, timeout=900,
    )
    res: dict[str, float] = {}
    for line in (proc.stderr or "").splitlines():
        s = line.strip()
        for key, tag in (("I:", "integrated"), ("LRA:", "lra"), ("Peak:", "peak")):
            if s.startswith(key):
                try:
                    res[tag] = float(s.split()[1])
                except (IndexError, ValueError):
                    pass
    return res


def mix_into_video(
    video: str | Path,
    *,
    out: str | Path,
    sfx_track: str | Path | None = None,
    bgm: str | Path | None = None,
    bgm_gain_db: float = -21.0,
    voice_gain_db: float = 2.0,
    sfx_gain_db: float = -4.0,
    target_lufs: float = TARGET_LUFS,
    ffmpeg_bin: str = "ffmpeg",
) -> dict:
    """把音效 / BGM 混进视频音轨，并做响度标准化。

    关键点：
      * 人声先做轻微压缩，保证清晰度与存在感
      * BGM 压到 −21 dB 左右（远低于人声），只做情绪底
      * 最后统一 `loudnorm` 到平台标准 —— 这是"听起来够响"的关键一步
    """
    cmd = [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y", "-i", str(video)]
    idx = 1
    sfx_i = bgm_i = None
    if sfx_track is not None:
        cmd += ["-i", str(sfx_track)]
        sfx_i = idx
        idx += 1
    if bgm is not None:
        cmd += ["-stream_loop", "-1", "-i", str(bgm)]
        bgm_i = idx
        idx += 1

    chains = [
        f"[0:a]volume={voice_gain_db}dB,"
        f"acompressor=threshold=-18dB:ratio=2.6:attack=6:release=200[vox]"
    ]
    labels = ["[vox]"]

    if sfx_i is not None:
        # ★ amix 要求各输入声道数一致：音效轨是单声道，复制成双声道。
        #   不一致会直接报错，不是"效果变差"。
        chains.append(f"[{sfx_i}:a]volume={sfx_gain_db}dB,pan=stereo|c0=c0|c1=c0[sfx]")
        labels.append("[sfx]")
    if bgm_i is not None:
        chains.append(f"[{bgm_i}:a]volume={bgm_gain_db}dB[bg]")
        labels.append("[bg]")

    chains.append(
        f"{''.join(labels)}amix=inputs={len(labels)}:duration=first"
        f":dropout_transition=0:normalize=0[mixed]"
    )
    chains.append(f"[mixed]loudnorm=I={target_lufs}:TP={TRUE_PEAK}:LRA=11[aout]")

    cmd += [
        "-filter_complex", ";".join(chains),
        "-map", "0:v", "-map", "[aout]",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
        "-threads", "1", "-filter_threads", "1",
        str(out),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    ok = proc.returncode == 0
    return {
        "ok": ok, "output": str(out),
        "error": "" if ok else (proc.stderr or "")[-500:],
    }


def verify_track(path: str | Path, ffmpeg_bin: str = "ffmpeg") -> dict:
    """确认音效轨真的有内容（不是静音文件）。

    ⚠️ 不用 `audioop` —— 它在 Python 3.13 已被移除（PEP 594）。
    直接用 FFmpeg 的 `volumedetect` 读峰值与平均电平。
    """
    p = Path(path)
    if not p.exists():
        return {"exists": False}
    with wave.open(str(p), "rb") as w:
        sr, n, ch = w.getframerate(), w.getnframes(), w.getnchannels()
    proc = subprocess.run(
        [ffmpeg_bin, "-hide_banner", "-i", str(p), "-af", "volumedetect",
         "-f", "null", "-"],
        capture_output=True, text=True, timeout=300,
    )
    out = proc.stderr or ""
    info: dict = {
        "exists": True, "seconds": round(n / max(1, sr), 3),
        "channels": ch, "sample_rate": sr, "size_bytes": p.stat().st_size,
    }
    for line in out.splitlines():
        if "max_volume:" in line:
            try:
                info["max_volume_db"] = float(line.split("max_volume:")[1].split("dB")[0])
            except (IndexError, ValueError):
                pass
        elif "mean_volume:" in line:
            try:
                info["mean_volume_db"] = float(line.split("mean_volume:")[1].split("dB")[0])
            except (IndexError, ValueError):
                pass
    # ≤ −90 dB 视作静音
    info["has_signal"] = info.get("max_volume_db", -99.0) > -90.0
    return info


def dump_plan(plan: SfxPlan, path: str | Path, extra: dict | None = None) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps({**plan.to_dict(), "events": [e.to_dict() for e in plan.events],
                    **(extra or {})}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return p


# ---------------------------------------------------------------------- 氛围音床

#: 调性 → 根音频率（Hz）。小调/低音区偏压抑，适合悬疑与正剧。
AMBIENT_ROOTS: dict[str, float] = {
    "tense": 55.0,     # A1，低沉压迫
    "neutral": 65.4,   # C2
    "warm": 73.4,      # D2
}


def ambient_bed_expr(dur: float, root: float = 55.0) -> str:
    """氛围音床的表达式：多正弦叠加 + 拍频 + 极慢 LFO。

    这是**没有 BGM 音源时的替代方案**，不是真正的配乐。能用它填掉
    "完全没有音乐"的空洞感，但音乐性（旋律、和声进行）不可能这样合成。

    做法：
      * 三个八度叠加（root / 1.5×root / 2×root）构一个空五度，听感开阔不冲突
      * 相邻声部留 ~0.4% 频率差 → 产生 0.2–0.4 Hz 拍频，有缓慢"呼吸"
      * 每个声部再加独立 LFO，避免整条音床一起起伏（那样很机械）
    """
    return (
        "aevalsrc='"
        f"0.115*sin(2*PI*{root}*t)*(0.62+0.38*sin(2*PI*0.061*t))"
        f"+0.075*sin(2*PI*{root * 1.004:.3f}*t)*(0.55+0.45*sin(2*PI*0.101*t+1.7))"
        f"+0.058*sin(2*PI*{root * 1.5:.3f}*t)*(0.45+0.55*sin(2*PI*0.047*t+0.9))"
        f"+0.036*sin(2*PI*{root * 2.002:.3f}*t)*(0.40+0.60*sin(2*PI*0.083*t+2.4))"
        f"+0.020*(2*random(0)-1)"
        f"':d={dur:.3f}:s=48000,"
        "lowpass=f=900,"
        # 整体再包一层极慢起伏，并保证首尾淡入淡出（避免切进切出的爆音）
        "afade=t=in:st=0:d=1.6:curve=exp,"
        f"afade=t=out:st={max(0.0, dur - 2.0):.3f}:d=2.0:curve=exp"
    )


def render_ambient_bed(
    total_seconds: float,
    out_path: str | Path,
    *,
    root_hz: float = 55.0,
    ffmpeg_bin: str = "ffmpeg",
) -> dict:
    """合成一条与成片等长的氛围音床（单声道 wav）。"""
    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    total = max(0.5, total_seconds)
    proc = subprocess.run(
        [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", ambient_bed_expr(total, root_hz),
         "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le", str(p)],
        capture_output=True, text=True, timeout=900,
    )
    ok = proc.returncode == 0 and p.exists()
    return {
        "ok": ok, "output": str(p), "root_hz": root_hz,
        "error": "" if ok else (proc.stderr or "")[-400:],
    }
