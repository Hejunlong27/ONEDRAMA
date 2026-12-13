"""字幕生成（规范 §11.3 / §12.4 第 9 项）。

时间戳**一律取时间线的真实音频时间**，不取剧本的预计时长。

支持两种格式：
  - SRT：通用可分发
  - ASS：可带样式，供 FFmpeg 烧录
"""

from __future__ import annotations

import os
from functools import lru_cache

from dataclasses import dataclass
from pathlib import Path

from autodrama.services.timeline import Timeline


def format_srt_time(seconds: float) -> str:
    """转 SRT 时间戳 HH:MM:SS,mmm。"""
    if seconds < 0:
        raise ValueError(f"negative timestamp: {seconds}")
    ms = int(round(seconds * 1000))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, msec = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{msec:03d}"


def format_ass_time(seconds: float) -> str:
    """转 ASS 时间戳 H:MM:SS.cc（厘秒）。"""
    if seconds < 0:
        raise ValueError(f"negative timestamp: {seconds}")
    cs = int(round(seconds * 100))
    h, rem = divmod(cs, 360_000)
    m, rem = divmod(rem, 6_000)
    s, centi = divmod(rem, 100)
    return f"{h:d}:{m:02d}:{s:02d}.{centi:02d}"


@dataclass(slots=True)
class SubtitleCue:
    index: int
    start: float
    end: float
    text: str
    #: ★ 样式名："" (Default) | "hook" | "fast"
    #:   hook 档（开场钩子/爆点）用放大+金黄，让观众眼睛被拽住
    style: str = ""


def build_cues(timeline: Timeline, *, min_duration: float = 0.4) -> list[SubtitleCue]:
    """从时间线抽取字幕条目。

    超过 `max_chars` 的长句会按标点拆分，让字幕更易读 —— 但**时间戳仍基于
    该镜头的真实区间**，只在区间内均分，不引入虚构时间。
    """
    raw: list[SubtitleCue] = []
    for item in timeline.items:
        text = (item.subtitle_text or "").strip()
        if not text:
            continue
        for chunk in split_for_subtitle(text):
            raw.append(
                SubtitleCue(
                    index=0,  # 真正的序号在分配阶段生成
                    start=item.start_seconds,
                    end=item.end_seconds,
                    text=chunk,
                    # ★ 按节奏档位分配字幕样式 —— 这是"视觉重音"的落点
                    style=_STYLE_BY_PACING.get(
                        getattr(item, "pacing", "normal") or "normal", ""
                    ),
                )
            )
    return _distribute_within_shots(raw, timeline, min_duration=min_duration)


def split_for_subtitle(text: str, max_chars: int = 28) -> list[str]:
    """按中文标点拆分长句。"""
    if len(text) <= max_chars:
        return [text]
    parts: list[str] = []
    buf = ""
    for ch in text:
        buf += ch
        if ch in "。！？；…" and len(buf) >= 6:
            parts.append(buf.strip())
            buf = ""
        elif ch in "，、" and len(buf) >= max_chars:
            parts.append(buf.strip())
            buf = ""
    if buf.strip():
        parts.append(buf.strip())
    return parts or [text]


def _distribute_within_shots(
    cues: list[SubtitleCue], timeline: Timeline, *, min_duration: float = 0.4
) -> list[SubtitleCue]:
    """把同一镜头内的多条字幕在该镜头的真实时间区间内均分。

    若均分后每条不足 `min_duration`，则合并为一条 —— 宁可字幕长一点也不
    让它在屏幕上闪一下就过去（短于 0.4s 的字幕实际不可读）。
    """
    out: list[SubtitleCue] = []
    for item in timeline.items:
        group = [
            c
            for c in cues
            if c.start == item.start_seconds and c.end == item.end_seconds
        ]
        if not group:
            continue

        span = item.end_seconds - item.start_seconds
        if len(group) > 1 and span / len(group) < min_duration:
            group = [
                SubtitleCue(
                    index=0,
                    start=item.start_seconds,
                    end=item.end_seconds,
                    text="".join(c.text for c in group),
                    style=group[0].style,
                )
            ]

        step = span / len(group)
        for i, cue in enumerate(group):
            out.append(
                SubtitleCue(
                    index=len(out) + 1,
                    start=round(item.start_seconds + i * step, 3),
                    end=round(item.start_seconds + (i + 1) * step, 3),
                    text=cue.text,
                    style=cue.style,
                )
            )
    return out


#: 节奏档位 → 字幕样式。normal/beat/hold 用默认样式，
#: 让 hook/fast 的放大变色保持稀缺性（全片都强调等于没强调）。
_STYLE_BY_PACING: dict[str, str] = {
    "hook": "hook",
    "fast": "fast",
}


def build_srt(cues: list[SubtitleCue]) -> str:
    blocks = []
    for cue in cues:
        blocks.append(
            f"{cue.index}\n"
            f"{format_srt_time(cue.start)} --> {format_srt_time(cue.end)}\n"
            f"{cue.text}\n"
        )
    return "\n".join(blocks)


ASS_HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font},{fontsize},&H00F2F2F2,&H000000FF,&H00141414,&H90000000,-1,0,0,0,100,100,0,0,1,{outline},1.5,{alignment},{margin_l},{margin_r},{margin_v},1
Style: Fast,{font},{fast_fontsize},&H00FFFFFF,&H000000FF,&H00141414,&H90000000,-1,0,0,0,100,100,0.8,0,1,{fast_outline},2.0,{alignment},{margin_l},{margin_r},{margin_v},1
Style: Hook,{font},{hook_fontsize},&H0028C8FF,&H000000FF,&H00101010,&H90000000,-1,0,0,0,100,100,1.4,0,1,{hook_outline},2.6,{alignment},{margin_l},{margin_r},{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

#: cue.style → ASS 样式名（颜色在 ASS 里是 &HAABBGGRR 反序）
_STYLE_LABELS: dict[str, str] = {"": "Default", "fast": "Fast", "hook": "Hook"}

#: 各档位的入场特效。
#: hook 用"弹一下"（放大到 109% 再回落到 100%）—— 全片最抓眼的一处，
#: 但只给 hook 用：到处都是强调，等于没有强调。
#: 注意：这里存的是**标签体**（不含花括号）。花括号由 build_ass 统一包一层 ——
#: 因为定位标签 `\an5\pos()` 必须和特效标签在同一个 {…} 块里。分开放的话，
#: 落在花括号外的定位标签会被 libass 当成**普通文字**直接画到画面上：
#: 实测成片字幕前面出现了一串字面的 "\an5\pos(240,518)"。
_STYLE_FX: dict[str, str] = {
    "": r"\fad(60,60)",
    "fast": r"\fad(80,50)\fscx104\fscy104\t(0,140,\fscx100\fscy100)",
    "hook": r"\fad(110,80)\t(0,150,\fscx109\fscy109)\t(150,300,\fscx100\fscy100)",
}


#: 中文字体候选（按优先级）。顺序原则：Linux 常见的开源字体在前，
#: Windows 内置字体在后 —— 两边的「先命中」都是本机真实存在的那个。
_FONT_CANDIDATES: tuple[str, ...] = (
    "Noto Sans CJK SC",
    "Noto Sans SC",
    "Source Han Sans SC",
    "WenQuanYi Zen Hei",
    "Microsoft YaHei",
    "SimHei",
    "PingFang SC",
)


def _system_fonts() -> set[str] | None:
    """列出系统已安装的字体族。拿不到就返回 None（表示「不知道」）。

    ## 为什么必须探测

    ASS 里写的是字体**族名**，libass 找不到就回退到默认字体 —— 在 Linux 上
    通常回退到不含汉字的字体，中文会变成一排方框。而 Windows 上写着
    "Microsoft YaHei" 一切正常，所以这个坑只会在部署到 Linux 时才炸，
    偏偏那时候已经在跑长任务了。

    ## 为什么用 fc-list 而不是硬编码判断

    `fc-list` 是 fontconfig 的标准工具，Linux 基本都有；Windows 上如果装了
    fontconfig 也能用。拿不到就返回 None，**不猜** —— 猜错会把 Windows 上
    正常的中文字幕改成方框，比不改更糟。
    """
    import shutil
    import subprocess

    exe = shutil.which("fc-list")
    if not exe:
        return None
    try:
        out = subprocess.run(
            [exe, ":", "family"],
            capture_output=True,
            text=True,
            timeout=5,
            encoding="utf-8",
            errors="ignore",
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    families: set[str] = set()
    for line in (out.stdout or "").splitlines():
        for name in line.split(","):
            name = name.strip()
            if name:
                families.add(name)
    return families or None


@lru_cache(maxsize=1)
def default_font() -> str:
    """选一个本机真有、且含汉字的字体族名。

    优先级：`ONEDRAMA_FONT` 环境变量 > 候选列表里第一个已安装的 > "Microsoft YaHei"。
    最后那个兜底是给「探测不出系统字体」的环境用的（Windows 默认有雅黑），
    保持历史行为，不让老机器的成片突然变样。
    """
    override = os.environ.get("ONEDRAMA_FONT", "").strip()
    if override:
        return override
    installed = _system_fonts()
    if installed:
        for candidate in _FONT_CANDIDATES:
            if candidate in installed:
                return candidate
    return "Microsoft YaHei"


def _wrap_cjk(text: str, max_chars: int) -> str:
    """按字数给中文长句手动断行。

    ## 为什么必须手动断

    ASS 的 `WrapStyle` 只对**有空格分词**的文本生效。中文没有空格，
    libass 会把整串汉字当成一个「词」，于是 24 个字的长句在 480px 宽的
    画面上横向溢出、两头被裁 —— 实测就是这样（WrapStyle 0/2 都一样）。

    断行优先落在标点后（。，、；：？！），没有标点再硬切，
    这样读起来不会把词劈开。
    """
    if max_chars <= 0 or len(text) <= max_chars:
        return text

    breakables = "。，、；：？！…—,.;:?!"
    lines: list[str] = []
    rest = text
    while len(rest) > max_chars:
        window = rest[:max_chars]
        cut = -1
        for i in range(len(window) - 1, max(0, max_chars // 3), -1):
            if window[i] in breakables:
                cut = i + 1  # 标点留在上一行
                break
        if cut <= 0:
            cut = max_chars
        lines.append(rest[:cut])
        rest = rest[cut:]
    if rest:
        lines.append(rest)
    return "\\N".join(lines)


def build_ass(
    cues: list[SubtitleCue],
    *,
    width: int = 1920,
    height: int = 1080,
    font: str = "",
    fontsize: int = 62,
    hook_fontsize: int = 80,
    fast_fontsize: int = 68,
    outline: int = 3,
    hook_outline: int = 5,
    fast_outline: int = 4,
    margin_v: int = 90,
    anchor_x: float | None = None,
    anchor_y: float | None = None,
) -> str:
    """生成可烧录的 ASS 字幕（三档样式）。

    字号与边距都按 **1080 宽基准**设定，换分辨率时自动等比缩放。

    ★ 这条不是可选优化：实测 480×864 的竖屏成片里，1080 基准的 62px
      字幕会横向溢出画面被裁掉两头（`机落地，不过三个小时` 只剩半句）。
      ASS 的 PlayResX/Y 会跟着视频尺寸走，但字号不会自己缩 —— 必须算。

    ★ 三档样式是"视觉重音"的落点：
        Hook     80px 金黄 + 弹一下   —— 开场钩子、爆点
        Fast     68px 纯白 + 微放大   —— 快切
        Default  62px 柔白            —— 常规叙事

    字幕整体比常规视频大一号（62 而非 46–50）—— 短视频多在小屏上看。
    """
    # 等比缩放：以 1080 宽为 1.0。放大方向不处理（超过 1080 保持原值，
    # 因为再大就真的会溢出，而不是"太小看不清"）。
    scale = min(1.0, (width or 1080) / 1080.0)
    if scale < 1.0:
        fontsize = max(14, round(fontsize * scale))
        hook_fontsize = max(16, round(hook_fontsize * scale))
        fast_fontsize = max(15, round(fast_fontsize * scale))
        outline = max(2, round(outline * scale))
        hook_outline = max(2, round(hook_outline * scale))
        fast_outline = max(2, round(fast_outline * scale))
        margin_v = max(24, round(margin_v * scale))
    margin_lr = max(16, round(60 * scale))

    # 空字体 = 让系统自己挑。硬编码 "Microsoft YaHei" 在 Linux 上会渲染成方框。
    font = font or default_font()
    header = ASS_HEADER.format(
        width=width, height=height, font=font,
        fontsize=fontsize,
        hook_fontsize=hook_fontsize,
        fast_fontsize=fast_fontsize,
        outline=outline,
        hook_outline=hook_outline,
        fast_outline=fast_outline,
        margin_l=margin_lr, margin_r=margin_lr, margin_v=margin_v,
        alignment=5 if (anchor_x is not None or anchor_y is not None) else 2,
    )
    # 可用宽度 = 画面宽 - 两侧边距；中文字宽约等于字号，据此算每行字数
    usable = max(1, (width or 1920) - 2 * margin_lr)
    lines = []
    for cue in cues:
        style = cue.style if cue.style in _STYLE_LABELS else ""
        size_for_wrap = {"hook": hook_fontsize, "fast": fast_fontsize}.get(style, fontsize)
        max_chars = max(6, int(usable / max(1, size_for_wrap)))
        text = _wrap_cjk(cue.text.replace("\n", "\\N"), max_chars)
        # 自由定位：`\an5` 把锚点设在文字正中，`\pos` 把它钉到归一化坐标。
        # 用 pos 而不是 MarginV —— MarginV 只能改「距底多远」，做不了拖拽。
        pos = ""
        if anchor_x is not None or anchor_y is not None:
            cx = int(round((width or 1920) * (0.5 if anchor_x is None else anchor_x)))
            cy = int(round((height or 1080) * (0.6 if anchor_y is None else anchor_y)))
            pos = f"\\an5\\pos({cx},{cy})"
        # ★ 定位与特效必须在同一个 {…} 块里。放到块外，libass 会把标签当文字画出来。
        tags = f"{pos}{_STYLE_FX[style]}"
        body = f"{{{tags}}}{text}" if tags else text
        lines.append(
            f"Dialogue: 0,{format_ass_time(cue.start)},{format_ass_time(cue.end)},"
            f"{_STYLE_LABELS[style]},,0,0,0,,{body}"
        )
    return header + "\n".join(lines) + "\n"


def write_srt(cues: list[SubtitleCue], path: str | Path) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(build_srt(cues), encoding="utf-8")
    return p


def write_ass(cues: list[SubtitleCue], path: str | Path, **kwargs) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(build_ass(cues, **kwargs), encoding="utf-8")
    return p
