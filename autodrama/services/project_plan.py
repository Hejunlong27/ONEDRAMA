"""制作方案（plan）：把 story.json 推导成可审阅、可编辑、带成本估算的分集计划。

## 这个模块存在的理由

`analyze` 产出的 story.json 是**给机器看的**：镜头、场景、节拍、重要度。
但使用者在动手前需要的是另一套东西：

  - 这片子到底多长？分几集？每集多少镜头？
  - 要跑多久？要占多少盘？
  - 哪些地方我不满意，能不能现在就改？

这三件事在出图之前就必须能回答。等到跑了 6 小时视频才发现「多了 40 集」，
返工成本是整条链路里最高的。所以方案是**流水线里唯一一处「先算再干」**。

## 估算的口径（全部来自实测，不是拍脑袋）

| 项 | 数值 | 来源 |
|---|---|---|
| 旁白语速 | 3.2 字/秒 | 《罗网》4 句实测（修掉「压低声音」后） |
| 单张出图 | 73 s | MOSS 2.2MP 实测（292 s / 4 张） |
| 单句配音 | 10.5 s | IndexTTS 实测（42 s / 4 句，含模型已加载） |
| 480p 视频 | 21.6 s / 每秒成片 | tela 8 步 + Spark 实测 |
| 1088p 视频 | 120 s / 每秒成片 | tela 8 步 + Spark 实测 |
| 每镜固定开销 | 80 s | tela 权重流式（5 帧与 73 帧 DiT 时间几乎相同，属固定成本） |

`768p` 没有实测，按像素比线性插值 —— 估算里会标注 `measured: false`，
不把插值当实测给出去。
"""

from __future__ import annotations

import math
from typing import Any

#: 实测旁白语速（字/秒）。低于 2 会显得拖沓，高于 4.5 听不清。
CHARS_PER_SECOND = 3.2

#: 镜头最短时长。再短观众看不清画面内容，字幕也来不及读。
MIN_SHOT_SECONDS = 2.5

#: 单集目标时长（分钟）。短剧平台主流是 6–10 分钟一集。
DEFAULT_EPISODE_MINUTES = 8.0

#: 实测耗时（秒）
SECONDS_PER_IMAGE = 73.0
SECONDS_PER_LINE_TTS = 10.5
#: 每镜一次的权重流式固定开销。`--shots` 批量能摊掉它，目前没做。
SECONDS_PER_SHOT_OVERHEAD = 80.0

#: 视频生成：每秒成片的耗时。key 与界面的分辨率档位一致。
VIDEO_SECONDS_PER_OUTPUT_SECOND: dict[str, float] = {
    "480p": 21.6,
    "768p": 45.0,   # 插值（像素比线性），未实测
    "1088p": 120.0,
}
VIDEO_RATE_MEASURED: dict[str, bool] = {"480p": True, "768p": False, "1088p": True}

#: 成片码率（Mbps）用于估盘。实测 1088p 约 10.9 Mbps，480p 约 2.6 Mbps。
VIDEO_BITRATE_MBPS: dict[str, float] = {"480p": 2.6, "768p": 5.0, "1088p": 10.9}
IMAGE_MB_PER_SHOT = 2.5
AUDIO_MB_PER_LINE = 0.18


def resolution_key(width: int, height: int) -> str:
    """把宽高映射到最近的分辨率档位（用于估算取哪个耗时）。"""
    mp = width * height / 1e6
    if mp <= 0.55:
        return "480p"
    if mp <= 1.25:
        return "768p"
    return "1088p"


def estimate_shot_seconds(
    shot: dict[str, Any], measured: float | None = None
) -> float:
    """单镜时长估算。

    优先级：**配音实测** > 台词字数 > 目标时长 > 默认值。

    为什么以字数为先（没有实测时）：TTS 实际时长和分镜预估能差 30%（实测同一句
    3.2 字/秒 vs 预估 3 秒）。方案阶段还没有配音，但**字数**是已知的，
    按字数推比按拍脑袋的目标值推准得多。

    为什么实测最优先：实测过一次就比任何推算都准。`ep_test` 那次 8 镜，
    按目标值算 28 秒、实际 39 秒 —— 差 39%，分集直接少了一集。
    """
    if measured and measured > 0:
        return round(max(MIN_SHOT_SECONDS, float(measured)), 2)
    text = str(shot.get("narration") or shot.get("line") or "").strip()
    if text:
        return round(max(MIN_SHOT_SECONDS, len(text) / CHARS_PER_SECOND + 0.35), 2)
    target = shot.get("duration_target_seconds")
    try:
        seconds = float(target)
    except (TypeError, ValueError):
        seconds = 0.0
    return round(max(MIN_SHOT_SECONDS, seconds or 3.5), 2)


def group_episodes(
    shots: list[dict[str, Any]], episode_seconds: float
) -> list[dict[str, Any]]:
    """按累计时长切集。

    ## 切点规则

    1. 累计到目标时长就切，但**绝不把一个镜头切两半**（一个镜头跨集会同时
       出现在两集的开头和结尾，观众会以为放重了）
    2. 切点优先落在场景边界：`scene_id` 变了才切，避免一集里出现半截场景
    3. 最后一集不足目标时长 40% 时并入上一集，不单独留一个 1 分钟的尾巴

    返回 `[{no, title, shot_ids, seconds}]`。
    """
    if not shots:
        return []
    episode_seconds = max(30.0, float(episode_seconds))

    groups: list[list[dict[str, Any]]] = [[]]
    acc = 0.0
    for shot in shots:
        dur = float(shot.get("seconds") or estimate_shot_seconds(shot))
        # 当前集已经过半，且这个镜头换了场景 → 就在这里切
        scene_changed = bool(groups[-1]) and shot.get("scene_id") != groups[-1][-1].get("scene_id")
        if groups[-1] and acc + dur > episode_seconds and (scene_changed or acc >= episode_seconds):
            groups.append([])
            acc = 0.0
        groups[-1].append(shot)
        acc += dur

    # 尾巴太短就并入上一集
    if len(groups) > 1:
        tail_seconds = sum(float(s.get("seconds") or 0) for s in groups[-1])
        if tail_seconds < episode_seconds * 0.4:
            groups[-2].extend(groups.pop())

    out: list[dict[str, Any]] = []
    for i, group in enumerate(groups, start=1):
        seconds = sum(float(s.get("seconds") or 0) for s in group)
        out.append(
            {
                "no": i,
                "title": f"第 {i} 集",
                "shot_ids": [str(s["shot_id"]) for s in group],
                "seconds": round(seconds, 2),
                "minutes": round(seconds / 60.0, 2),
            }
        )
    return out


def build_plan(
    story: dict[str, Any],
    settings: dict[str, Any] | None = None,
    *,
    source_chars: int = 0,
    style: dict[str, str] | None = None,
    disk_free_gb: float | None = None,
    measured_seconds: dict[str, float] | None = None,
    coverage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """生成方案。纯函数，不读盘（调用方把盘容量传进来）。"""
    settings = settings or {}
    raw_shots = story.get("shots") or []

    episode_minutes = float(settings.get("episode_minutes") or DEFAULT_EPISODE_MINUTES)
    width = int(settings.get("width") or 1088)
    height = int(settings.get("height") or 1920)
    res = resolution_key(width, height)
    rate = VIDEO_SECONDS_PER_OUTPUT_SECOND[res]

    measured = dict(measured_seconds or {})
    shots: list[dict[str, Any]] = []
    for i, s in enumerate(raw_shots, start=1):
        seconds = estimate_shot_seconds(s, measured.get(str(s.get("shot_id"))))
        text = str(s.get("narration") or "")
        shots.append(
            {
                "shot_id": str(s.get("shot_id") or f"shot_{i:03d}"),
                "order_index": int(s.get("order_index") or i),
                "scene_id": str(s.get("scene_id") or ""),
                "seconds": seconds,
                "chars": len(text),
                "pacing": str(s.get("pacing") or "normal"),
                "shot_size": str(s.get("shot_size") or ""),
                "camera": str(s.get("camera") or ""),
                "has_dialogue": bool(s.get("has_dialogue")),
                "narration": text,
                "visual_content": str(s.get("visual_content") or ""),
                "image_prompt": str(s.get("image_prompt") or ""),
            }
        )

    episodes = group_episodes(shots, episode_minutes * 60.0)
    ep_of = {sid: ep["no"] for ep in episodes for sid in ep["shot_ids"]}
    for shot in shots:
        shot["episode_no"] = ep_of.get(shot["shot_id"], 1)

    total_seconds = sum(s["seconds"] for s in shots)
    n = len(shots)
    video_gpu_seconds = total_seconds * rate + n * SECONDS_PER_SHOT_OVERHEAD
    image_gpu_seconds = n * SECONDS_PER_IMAGE
    tts_gpu_seconds = n * SECONDS_PER_LINE_TTS

    disk_gb = (
        n * IMAGE_MB_PER_SHOT
        + total_seconds * VIDEO_BITRATE_MBPS[res] / 8.0
        + n * AUDIO_MB_PER_LINE
    ) / 1024.0
    # 中间产物（分段渲染 + 缓存）大约是成片的 1.8 倍
    disk_with_work_gb = disk_gb * 1.8

    estimate = {
        "shots": n,
        "episodes": len(episodes),
        "total_seconds": round(total_seconds, 1),
        "total_minutes": round(total_seconds / 60.0, 1),
        "video_gpu_hours": round(video_gpu_seconds / 3600.0, 1),
        "image_gpu_hours": round(image_gpu_seconds / 3600.0, 1),
        "tts_gpu_hours": round(tts_gpu_seconds / 3600.0, 1),
        "gpu_hours_total": round(
            (video_gpu_seconds + image_gpu_seconds + tts_gpu_seconds) / 3600.0, 1
        ),
        "wall_hours_total": round(
            (video_gpu_seconds + image_gpu_seconds + tts_gpu_seconds) / 3600.0, 1
        ),
        "disk_gb": round(disk_gb, 1),
        "disk_with_work_gb": round(disk_with_work_gb, 1),
        "resolution": f"{width}x{height}",
        "resolution_key": res,
        "video_rate_measured": VIDEO_RATE_MEASURED[res],
        "fixed_overhead_hours": round(n * SECONDS_PER_SHOT_OVERHEAD / 3600.0, 1),
    }

    warnings: list[dict[str, Any]] = []

    # 覆盖度：分析阶段对原文有硬截断（14000 字）。长片必须先知道这一点，
    # 否则会以为「跑了 120 分钟」，实际只拍了开头的 10%。
    if coverage and coverage.get("truncated"):
        warnings.append(
            {
                "level": "error",
                "code": "coverage_low",
                "message": (
                    f"原文 {coverage.get('source_chars')} 字，实际只分析了前 "
                    f"{coverage.get('analyzed_chars')} 字"
                    f"（{float(coverage.get('ratio') or 0) * 100:.1f}%）。"
                    "当前方案只覆盖开头这一段，要做长篇必须分卷分析（尚未实现）。"
                ),
            }
        )

    if n == 0:
        warnings.append(
            {"level": "error", "code": "no_shots", "message": "没有镜头。先跑「分析小说」。"}
        )
    else:
        target_seconds = episode_minutes * 60.0 * len(episodes)
        if total_seconds < target_seconds * 0.7:
            warnings.append(
                {
                    "level": "warn",
                    "code": "under_target",
                    "message": (
                        f"当前方案 {estimate['total_minutes']} 分钟，比目标（{len(episodes)} 集 × "
                        f"{episode_minutes:g} 分钟）少很多。要么加大章数，要么调短单集时长，"
                        "否则每集会偏薄。"
                    ),
                }
            )
        if estimate["gpu_hours_total"] > 24:
            warnings.append(
                {
                    "level": "warn",
                    "code": "long_gpu_time",
                    "message": (
                        f"按当前分辨率预计要 {estimate['gpu_hours_total']} 小时 GPU。"
                        f"其中 {estimate['fixed_overhead_hours']} 小时是每镜固定开销（权重流式），"
                        "可以用更低档的分辨率先跑通再补拍。"
                    ),
                }
            )
        if n >= 400:
            warnings.append(
                {
                    "level": "info",
                    "code": "batch_needed",
                    "message": (
                        f"{n} 个镜头意味着 {n} 次模型加载。批量化（一次进程跑多镜）"
                        "能把固定开销压掉大半，目前还没做。"
                    ),
                }
            )
        if disk_free_gb is not None and disk_with_work_gb > disk_free_gb * 0.8:
            warnings.append(
                {
                    "level": "error",
                    "code": "disk_tight",
                    "message": (
                        f"需要约 {disk_with_work_gb} GB（含中间产物），"
                        f"当前可用 {disk_free_gb:.0f} GB。先清盘或分批跑。"
                    ),
                }
            )

    return {
        "version": 1,
        "source_chars": source_chars,
        "title": str((story.get("bible") or {}).get("title") or ""),
        "logline": str((story.get("bible") or {}).get("logline") or ""),
        "target": {
            "episode_minutes": episode_minutes,
            "episodes": len(episodes),
            "total_minutes": estimate["total_minutes"],
            "resolution": estimate["resolution"],
            "style_id": (style or {}).get("id") or "",
            "style_name": (style or {}).get("name") or "",
            "style_source": (style or {}).get("source") or "",
        },
        "episodes": episodes,
        "shots": shots,
        "estimate": estimate,
        "warnings": warnings,
    }


#: 方案里允许使用者改的镜头字段。白名单而不是黑名单 ——
#: 方案是「审阅后修改」的载体，不能成为往 story.json 注任意字段的后门。
EDITABLE_SHOT_FIELDS: tuple[str, ...] = (
    "seconds",
    "narration",
    "image_prompt",
    "pacing",
    "episode_no",
    "visual_content",
)


def apply_plan(story: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
    """把方案里的修改写回 story.json。

    ## 为什么写回 story.json 而不是让下游读 plan.json

    cast / script / images / videos 全都读 story.json。让它们各读一份 plan.json，
    等于在 5 个地方维护「镜头真相」。写回一处，下游零改动 —— 这是最小改动面。

    ## 允许改什么

    只有 `EDITABLE_SHOT_FIELDS` 白名单里的字段。`shot_id` 不可改（是文件名、
    是缓存键、是时间轴主键，改了等于换一个镜头）。镜头可以删、可以重排。

    `seconds` 落的字段是 `duration_target_seconds`：方案里的时长是**目标**，
    TTS 实测出来后会被实测值覆盖（videos 阶段已按 timeline 走）。
    """
    edited_shots = {str(s["shot_id"]): s for s in (plan.get("shots") or [])}
    kept: list[dict[str, Any]] = []

    for shot in story.get("shots") or []:
        sid = str(shot.get("shot_id") or "")
        edit = edited_shots.get(sid)
        if edit is None:
            # 方案里没有这一镜 = 使用者删掉了它
            continue
        merged = dict(shot)
        for field in EDITABLE_SHOT_FIELDS:
            if field not in edit:
                continue
            value = edit[field]
            if field == "seconds":
                try:
                    merged["duration_target_seconds"] = round(
                        max(MIN_SHOT_SECONDS, float(value)), 2
                    )
                except (TypeError, ValueError):
                    continue
            elif field == "episode_no":
                try:
                    merged["episode_no"] = int(value)
                except (TypeError, ValueError):
                    continue
            else:
                merged[field] = str(value)
        kept.append(merged)

    # 顺序以方案为准（使用者可能调过顺序）
    order = {str(s["shot_id"]): i for i, s in enumerate(plan.get("shots") or [])}
    kept.sort(key=lambda s: order.get(str(s.get("shot_id")), 10**6))
    for i, shot in enumerate(kept, start=1):
        shot["order_index"] = i

    out = dict(story)
    out["shots"] = kept
    out["plan_applied_at"] = _now()
    return out


def _now() -> float:
    import time

    return round(time.time(), 3)


def plan_summary(plan: dict[str, Any]) -> str:
    """一行摘要，给日志和任务标题用。"""
    est = plan.get("estimate") or {}
    return (
        f"{est.get('shots', 0)} 镜 / {est.get('episodes', 0)} 集 / "
        f"{est.get('total_minutes', 0)} 分钟 / 约 {est.get('gpu_hours_total', 0)} 小时"
    )


def ceil_episodes_for_minutes(total_minutes: float, episode_minutes: float) -> int:
    """给「我要 120 分钟」这类目标算需要多少集。"""
    if episode_minutes <= 0:
        return 0
    return max(1, math.ceil(total_minutes / episode_minutes))
