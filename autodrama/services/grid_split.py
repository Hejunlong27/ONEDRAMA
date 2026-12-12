"""宫格分镜裁切。

## 为什么用宫格

实测数据（即梦 4.0）：

| 方案 | 4 个镜头 | 每格分辨率 | 进程数 | 参考图上传 |
|---|---|---|---|---|
| 串行 i2i | ~160 s | 2560×1440 | 4 | 4 次 |
| 并发 4 i2i | 32–39 s | 2560×1440 | 4 | 4 次 |
| **16:9 4K 宫格 ×1** | **34.6 s** | **2702×1520** | **1** | **0 次** |

宫格与"并发 4"效率相当，但：
  - 只需 **1 个进程**（并发多了会互相抢带宽/触发限流）
  - **不上传参考图**（纯 t2i），省掉每次 ~20 s 的上传开销
  - **格子间一致性天然统一** —— 同一张图里画出来的，角色、画风、光影自动对齐
  - 分辨率反而更高（2702×1520 > 成片 1920×1080）

## 为什么要内缩（inset）

模型会在格子之间画分割线（"细白线"）。直接四等分会把线带进画面边缘。
所以裁切时四周内缩若干像素，把线切掉。
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

FFMPEG = "ffmpeg"

#: 常见网格配置：(列数, 行数, 名称)
GRID_LAYOUTS = {
    "2x2": (2, 2),
    "2x3": (2, 3),
    "3x3": (3, 3),
    "1x2": (1, 2),
    "2x1": (2, 1),
}


class GridError(RuntimeError):
    pass


@dataclass(slots=True)
class GridCell:
    index: int          # 1 起，按「左上→右→下」顺序
    row: int
    col: int
    path: Path
    width: int
    height: int


@dataclass(slots=True)
class GridSplitResult:
    ok: bool
    cells: list[GridCell]
    grid: str
    source: Path | None = None
    source_size: tuple[int, int] = (0, 0)
    error: str = ""


def split_grid(
    src: str | Path,
    out_dir: str | Path,
    *,
    grid: str = "2x2",
    inset_px: int = 10,
    tag: str = "cell",
    ffmpeg_bin: str = FFMPEG,
    width: int | None = None,
    height: int | None = None,
) -> GridSplitResult:
    """把一张宫格图切成 N 格。

    Args:
        grid: `"2x2"` / `"2x3"` / `"3x3"` 等，见 `GRID_LAYOUTS`
        inset_px: 每格四周内缩像素，用于切掉格子间的分割线
        width/height: 指定则把每格缩放到该尺寸（None 则保持原始大小）
    """
    s, d = Path(src), Path(out_dir)
    if not s.exists():
        return GridSplitResult(ok=False, cells=[], grid=grid, error=f"source not found: {s}")

    if grid not in GRID_LAYOUTS:
        return GridSplitResult(
            ok=False, cells=[], grid=grid,
            error=f"unsupported grid '{grid}'，可选 {sorted(GRID_LAYOUTS)}",
        )
    cols, rows = GRID_LAYOUTS[grid]

    # ---- 探测源图尺寸（用 ffprobe，不猜）
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=p=0", str(s)],
            capture_output=True, text=True, timeout=60,
        )
        w_str, h_str = proc.stdout.strip().split(",")[:2]
        sw, sh = int(w_str), int(h_str)
    except Exception as exc:  # noqa: BLE001
        return GridSplitResult(ok=False, cells=[], grid=grid,
                               error=f"probe failed: {exc}")

    cw, ch = sw // cols, sh // rows
    if cw <= 0 or ch <= 0:
        return GridSplitResult(ok=False, cells=[], grid=grid,
                               error=f"source too small: {sw}x{sh} for {grid}")

    d.mkdir(parents=True, exist_ok=True)
    cells: list[GridCell] = []
    for r in range(rows):
        for c in range(cols):
            idx = r * cols + c + 1
            x = c * cw + inset_px
            y = r * ch + inset_px
            cw_in = cw - inset_px * 2
            ch_in = ch - inset_px * 2
            if cw_in <= 0 or ch_in <= 0:
                return GridSplitResult(ok=False, cells=[], grid=grid,
                                       error=f"inset {inset_px} too large for cell {cw}x{ch}")

            out = d / f"{tag}_{idx:02d}.jpg"
            vf = f"crop={cw_in}:{ch_in}:{x}:{y}"
            if width and height:
                vf += f",scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height}"

            cmd = [
                ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(s), "-vf", vf, "-frames:v", "1",
                # ★ 线程限制放输出侧才生效（见 normalize.py 的说明）
                "-threads", "1", "-filter_threads", "1",
                "-q:v", "2", "-pix_fmt", "yuvj420p", str(out),
            ]
            try:
                pr = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            except subprocess.TimeoutExpired:
                return GridSplitResult(ok=False, cells=cells, grid=grid, error="crop timeout")
            if pr.returncode != 0 or not out.exists() or out.stat().st_size == 0:
                return GridSplitResult(
                    ok=False, cells=cells, grid=grid,
                    error=f"cell {idx} crop failed: {pr.stderr.strip()[:150]}",
                )
            ow, oh = (width, height) if (width and height) else (cw_in, ch_in)
            cells.append(GridCell(index=idx, row=r, col=c, path=out, width=ow, height=oh))

    return GridSplitResult(ok=True, cells=cells, grid=grid,
                           source=s, source_size=(sw, sh))


def build_grid_prompt(
    *,
    style_text: str,
    character_desc: str,
    cells: list[str],
    cols: int = 2,
    rows: int = 2,
    horizontal: bool = True,
) -> str:
    """拼装宫格出图提示词。

    要点：
      1. **画风在最前**（模型对开头风格词敏感）
      2. **角色描述重复一次**并加"同一角色"强调，否则模型可能每格画不同的人
      3. 明确说"细线分割""等大格子""无文字无数字" —— 不然会出现格号、边框装饰
      4. 逐格给出内容，用方位词定位（左上/右上/左下/右下）
    """
    positions = _positions(cols, rows)
    lines = []
    for i, content in enumerate(cells):
        pos = positions[i] if i < len(positions) else f"第{i+1}格"
        lines.append(f"{pos}—{content}")
    body = "；".join(lines)

    ratio_note = "整体横画幅" if horizontal else "整体竖画幅"
    return (
        f"一张 {cols}×{rows} 宫格分镜图，用细线分割成{cols*rows}个等大的格子，{ratio_note}。"
        f"{style_text}。"
        f"全图所有格子必须是**同一个角色**：{character_desc}。"
        f"每格为完整构图，四格风格、光线、配色完全统一。"
        f"无文字、无数字、无格号、无边框装饰。"
        f"内容：{body}。"
    )


def _positions(cols: int, rows: int) -> list[str]:
    if cols == 2 and rows == 2:
        return ["左上格", "右上格", "左下格", "右下格"]
    if cols == 3 and rows == 3:
        return [
            "左上格", "上中格", "右上格",
            "左中格", "中心格", "右中格",
            "左下格", "下中格", "右下格",
        ]
    names: list[str] = []
    for r in range(rows):
        for c in range(cols):
            names.append(f"第{r+1}行第{c+1}列")
    return names
