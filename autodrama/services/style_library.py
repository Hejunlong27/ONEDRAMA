"""画风库：306 条画风提示词的结构化查询接口。

## 来源

RHSTORY 网页端 `POST /aivideo/styles/list` 的服务端权威响应，
由 `scripts/parse_style_library.py` 解析成 `autodrama/data/styles.json`。

## 为什么单独抽一层

出图提示词 = **画风前缀 + 主体描述**。画风不该硬编码在业务代码里，
而应该是可枚举、可切换、可校验的配置：

  - 同一个故事可以整体换画风重出一遍（改一个 key）
  - 不同镜头可以局部换画风（如回忆用黑白、现实用彩色）
  - 画风库共有 306 条，业务侧只需要知道 key

## ⚠️ 数据质量说明（源数据的问题，已如实标记）

306 条里有 **137 条**的「中文提示词」栏实际填的是英文（与 English 完全相同）。
这不是解析错误。`prompt_for(lang="zh")` 会自动回退，并在返回值里标注实际用的是哪种语言，
**不会假装给你一段中文**。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

DEFAULT_PATH = Path(__file__).resolve().parents[1] / "data" / "styles.json"

#: 项目默认画风。漫剧偏向 2D，故取日式赛璐璐；可随时改。
#: 备选：cinematic（电影超写实）/ ink-wash（水墨写意）/ digital-art（数字厚涂）
DEFAULT_STYLE_KEY = "cel-shading"


class StyleNotFound(KeyError):
    pass


@dataclass(slots=True)
class Style:
    id: int
    key: str
    name: str
    name_en: str
    group: str
    group_name: str
    prompt_zh: str
    prompt_en: str
    sort_order: int
    #: 源数据里「中文提示词」栏实际是英文时为 True
    prompt_zh_is_english: bool = False

    @property
    def label(self) -> str:
        return f"{self.name} ({self.key})"

    def prompt(self, lang: str = "zh") -> tuple[str, str]:
        """取提示词。返回 (文本, 实际语言)。

        ★ 当请求中文而该条只有英文时，**回退到英文并如实告知**
          —— 不返回空串，也不假装那是中文。
        """
        if lang == "en":
            return self.prompt_en or self.prompt_zh, "en"
        if self.prompt_zh and not self.prompt_zh_is_english:
            return self.prompt_zh, "zh"
        if self.prompt_en:
            return self.prompt_en, "en"
        return self.prompt_zh, "zh"

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "key": self.key,
            "name": self.name,
            "name_en": self.name_en,
            "group": self.group,
            "group_name": self.group_name,
            "prompt_zh_is_english": self.prompt_zh_is_english,
        }


class StyleLibrary:
    def __init__(self, path: str | Path = DEFAULT_PATH) -> None:
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(
                f"画风库不存在: {p}\n请先跑 scripts/parse_style_library.py"
            )
        raw = json.loads(p.read_text(encoding="utf-8"))
        self.meta: dict = raw.get("source", {})
        self.total: int = raw.get("total", 0)
        self.groups: list[dict] = raw.get("groups", [])
        self.styles: list[Style] = [
            Style(
                id=int(s["id"]),
                key=str(s["key"]),
                name=str(s.get("name", "")),
                name_en=str(s.get("name_en", "")),
                group=str(s.get("group", "")),
                group_name=str(s.get("group_name", "")),
                prompt_zh=str(s.get("prompt_zh", "")),
                prompt_en=str(s.get("prompt_en", "")),
                sort_order=int(s.get("sort_order", 0)),
                prompt_zh_is_english=bool(s.get("prompt_zh_is_english", False)),
            )
            for s in raw.get("styles", [])
        ]
        self._by_key = {s.key: s for s in self.styles}
        self._by_id = {s.id: s for s in self.styles}

    # ------------------------------------------------------------------ 查询

    def __len__(self) -> int:
        return len(self.styles)

    def get(self, key_or_id: str | int) -> Style:
        if isinstance(key_or_id, int) or (isinstance(key_or_id, str) and key_or_id.isdigit()):
            s = self._by_id.get(int(key_or_id))
        else:
            s = self._by_key.get(str(key_or_id))
        if s is None:
            raise StyleNotFound(
                f"没有这个画风: {key_or_id}。可用 key 示例: "
                f"{[x.key for x in self.styles[:6]]}"
            )
        return s

    def maybe(self, key_or_id: str | int | None) -> Style | None:
        if key_or_id is None or key_or_id == "":
            return None
        try:
            return self.get(key_or_id)
        except StyleNotFound:
            return None

    def in_group(self, group: str) -> list[Style]:
        """group 支持稳定 key（2d）或中文名（2D）。"""
        return [
            s for s in self.styles
            if s.group == group or s.group_name == group
        ]

    def search(self, keyword: str, *, limit: int = 20) -> list[Style]:
        """按 key / 名称（中英）/ 提示词片段模糊搜。"""
        kw = (keyword or "").strip().lower()
        if not kw:
            return []
        hits: list[tuple[int, Style]] = []
        for s in self.styles:
            score = 0
            if kw == s.key.lower():
                score = 100
            elif kw in s.key.lower():
                score = 60
            elif kw in s.name.lower():
                score = 50
            elif kw in s.name_en.lower():
                score = 40
            elif kw in s.prompt_zh.lower():
                score = 20
            elif kw in s.prompt_en.lower():
                score = 10
            if score:
                hits.append((score, s))
        hits.sort(key=lambda t: (-t[0], t[1].sort_order))
        return [s for _, s in hits[:limit]]

    # ------------------------------------------------------------------ 提示词

    def prompt_for(self, key_or_id: str | int | None, lang: str = "zh") -> str:
        """取画风提示词文本。key 为空时用项目默认画风。"""
        style = self.maybe(key_or_id) or self.get(DEFAULT_STYLE_KEY)
        text, _actual = style.prompt(lang)
        return text

    def prompt_with_lang(self, key_or_id: str | int | None, lang: str = "zh") -> tuple[str, str, Style]:
        """返回 (文本, 实际语言, 画风对象) —— 便于调用方记录「实际用了哪种语言」。"""
        style = self.maybe(key_or_id) or self.get(DEFAULT_STYLE_KEY)
        text, actual = style.prompt(lang)
        return text, actual, style

    def compose(self, style_key: str | int | None, subject_prompt: str, *, lang: str = "zh") -> str:
        """★ 拼装最终出图提示词：画风前缀 + 主体描述。

        画风放在前面（模型对开头的风格词更敏感），主体在后。
        """
        style_text, _actual, _style = self.prompt_with_lang(style_key, lang)
        subject = (subject_prompt or "").strip()
        if not style_text:
            return subject
        return f"{style_text}，{subject}" if lang == "zh" else f"{style_text}. {subject}"

    # ------------------------------------------------------------------ 报告

    def summary(self) -> dict:
        return {
            "total": self.total,
            "groups": [{"key": g["key"], "name": g["name"], "count": g.get("count")} for g in self.groups],
            "default_style": DEFAULT_STYLE_KEY,
            "zh_english_fallback": sum(1 for s in self.styles if s.prompt_zh_is_english),
        }

    def list_keys(self, *, group: str | None = None, limit: int | None = None) -> list[str]:
        pool = self.in_group(group) if group else self.styles
        keys = [s.key for s in pool]
        return keys[:limit] if limit else keys


@lru_cache(maxsize=1)
def load_library(path: str | None = None) -> StyleLibrary:
    """单例加载。306 条 JSON 只有几百 KB，缓存起来避免重复 IO。"""
    return StyleLibrary(path or DEFAULT_PATH)


# ====================================================================== 精修预设
#
# 上面那 306 条是「可枚举的库」，覆盖广但精度一般（很多条只有一句风格名）。
# 下面这 10 条是**人工精修**的完整提示词：把风格特征拆到材质、光比、色彩秩序、
# 镜头语言都写清楚，能直接压住整张图的调性。
#
# 两级结构是刻意的：
#   - 精修预设做「默认选项」—— 用户不该在 306 条里翻半小时
#   - 扩展库做「想找更特殊的风格时再进」
#
# ## 关于第 4 条（真人古偶）的清理
#
# 原文里混了编写指令：「核心描述：…生成时必须把这些风格特征落实到角色造型…，
# 而不是只写风格名称」。那是给人看的说明。直接喂给模型，模型会试图把「说明文字」
# 这件事画出来。所以这里只留视觉特征，指令性文字剥掉。

CURATED_NEGATIVE = (
    "worst quality, lowres, blurry, jpeg artifacts, watermark, logo, signature, "
    "text, subtitles, deformed hands, extra fingers, mutated limbs, "
    "duplicated face, asymmetric eyes, plastic skin, oversaturated"
)


@dataclass(frozen=True, slots=True)
class CuratedStyle:
    id: str
    name: str
    group: str
    prompt: str
    negative: str = ""
    note: str = ""


CURATED_STYLES: tuple[CuratedStyle, ...] = (
    CuratedStyle(
        id="jrpg_cg",
        name="日式幻想 CG",
        group="动画",
        note="JRPG 过场质感，理想化角色，适合奇幻冒险",
        prompt=(
            "JRPG-inspired fantasy CG look, Japanese console-game cinematic character render, "
            "anime-real idealized character aesthetics, refined hair strands and luminous eyes, "
            "sleek fantasy armor, layered leather metal feather and fabric costume design, "
            "asymmetrical modern fantasy outfit language, graceful but dramatic character posing, "
            "cool silver-blue cinematic highlights, delicate skin shading, "
            "romantic melancholic atmosphere, polished high-end game-cinematic finish"
        ),
        negative="chibi, super-deformed, western cartoon proportions",
    ),
    CuratedStyle(
        id="guoman_3d",
        name="3D 半写实国漫",
        group="动画",
        note="虚幻引擎质感与写实骨相，最贴近主流国漫短剧",
        prompt=(
            "3D 半写实国漫风，非真人实拍，电影级 3D CG 渲染，虚幻引擎 5 画面质感，"
            "东方审美与古装结构，真实人体比例和写实骨相，细腻的皮肤、头发、布料、皮革、"
            "金属和木石材质，PBR 物理渲染，柔和次表面散射，自然体积光与电影级布光，"
            "低饱和电影调色，浅景深，角色身份与服装稳定，高清细节"
        ),
        negative="照片感, 真人实拍, 二次元夸张比例, 卡通比例",
    ),
    CuratedStyle(
        id="ghibli",
        name="吉卜力手绘",
        group="动画",
        note="水彩手绘肌理与自然天光，治愈向题材",
        prompt=(
            "吉卜力手绘动画，宫崎骏原生治愈画风，真实水彩手绘肌理，自然天光光影，"
            "清新柔和配色，细腻手绘线条，治愈自然氛围"
        ),
        negative="3D render, CGI, photorealistic skin",
    ),
    CuratedStyle(
        id="gufeng_live",
        name="真人古偶唯美柔光",
        group="真人质感",
        note="古装唯美柔光、飘逸衣袂，适合古偶情感戏",
        prompt=(
            "古偶唯美柔光，古装人物的唯美姿态，柔光肤色，飘逸衣袂，花树亭台与浪漫氛围，"
            "精致妆造，轻盈色彩，梦幻景深，情绪化叙事，统一主色与清晰辅色，"
            "稳定色彩秩序，符合角色身份的配色，明确主光与轮廓光，"
            "符合情绪的明暗层次，角色中心构图与清晰剪影，"
            "与世界观统一的背景空间，叙事道具与材质细节"
        ),
        negative="modern clothing, streetwear, harsh flash lighting",
    ),
    CuratedStyle(
        id="street_cartoon",
        name="美式街头动作卡通",
        group="卡通",
        note="粗描边、简化形体，动作场面有张力",
        prompt=(
            "American street-action cartoon style, bold outlines, "
            "muscular but simplified character shapes, neon or urban color accents, "
            "gritty but kid-friendly atmosphere, expressive character rendering"
        ),
        negative="3D render, photorealistic, anime",
    ),
    CuratedStyle(
        id="experimental_anime",
        name="强视觉实验日漫",
        group="动画",
        note="大色块与非常规机位，适合意识流段落",
        prompt=(
            "Japanese experimental anime visual style, clean stylized linework, "
            "bold flat color fields, graphic spatial rhythm, unusual camera angles, "
            "minimal symbolic backgrounds, sharp emotional tone"
        ),
        negative="3D render, photorealistic, cluttered detail",
    ),
    CuratedStyle(
        id="soulslike",
        name="魂系游戏美术",
        group="动画",
        note="废墟史诗感、冷调低饱和，压抑沉重",
        prompt=(
            "soulslike dark game-art look, ruined epic atmosphere, "
            "heavy medieval-fantasy design language, ash, stone, metal and worn cloth texture, "
            "cold desaturated palette, lonely heroic scale, ritualistic composition, "
            "oppressive boss-level presence, cinematic game lighting"
        ),
        negative="bright cartoon fantasy, chibi, cheerful palette",
    ),
    CuratedStyle(
        id="xianxia",
        name="仙侠玄幻",
        group="真人质感",
        note="云山玉青金配色，仙门建筑与漂浮衣料",
        prompt=(
            "Chinese xianxia fantasy live-action look, ethereal mountain mist, "
            "elegant flowing costumes, soft celestial light, "
            "jade, white, cyan and gold palette, graceful magical atmosphere, "
            "floating fabric movement, refined palace or sect architecture, "
            "controlled volumetric haze, romantic fantasy scale"
        ),
        negative="modern architecture, urban street, overexposed highlight clipping",
    ),
    CuratedStyle(
        id="surreal_film",
        name="超现实电影",
        group="真人质感",
        note="空间逻辑不可能但成立，文艺向",
        prompt=(
            "surreal live-action film look, impossible spatial logic, "
            "symbolic visual logic, dreamlike continuity, poetic composition, "
            "unexpected juxtaposition, restrained but uncanny color, soft haze, "
            "philosophical mood, cinematic art-house surrealism"
        ),
        negative="fantasy spectacle overload, generic blockbuster lighting",
    ),
    CuratedStyle(
        id="satire_cartoon",
        name="美式讽刺家庭卡通",
        group="卡通",
        note="粗线条平涂、日常夸张表情，喜剧向",
        prompt=(
            "American satirical TV cartoon style, simple thick outlines, flat bright colors, "
            "simplified everyday backgrounds, exaggerated everyday expressions, "
            "clean TV-cartoon finish"
        ),
        negative="3D render, anime, detailed shading",
    ),
)

_CURATED_BY_ID = {s.id: s for s in CURATED_STYLES}

#: 项目缺省画风。选国漫而不是日式赛璐璐：本项目主打国产小说改编短剧，
#: 3D 半写实的观感最接近它们在抖音/红果上看到的东西。
DEFAULT_PROJECT_STYLE = "guoman_3d"


def curated_styles() -> list[dict]:
    """给界面的精修预设（顺序即推荐顺序）。"""
    return [
        {
            "id": s.id,
            "name": s.name,
            "group": s.group,
            "note": s.note,
            "prompt": s.prompt,
            "negative": s.negative,
        }
        for s in CURATED_STYLES
    ]


def get_curated(style_id: str | None) -> CuratedStyle | None:
    return _CURATED_BY_ID.get(str(style_id or ""))


def resolve_style(
    settings: dict | None = None,
    options: dict | None = None,
) -> dict:
    """把项目设置翻译成实际要用的画风。**这是唯一的画风入口。**

    优先级（高 → 低）：
        1. `options.style_prompt` —— 本次阶段执行的临时覆盖
        2. `settings.style_prompt` —— 项目自定义提示词（可叠加在预设之上）
        3. `settings.style_id` 命中精修预设
        4. `settings.style_id` 命中 306 条扩展库
        5. 缺省精修预设（3D 半写实国漫）

    返回 `{id, name, prompt, negative, source}`，`source ∈ {custom, curated, library, default}`。

    ## 为什么自定义与预设走同一条通路

    如果自定义单独开一个分支（比如「有自定义就不拼预设」），就会出现
    「内置生效、自定义不生效」或者反过来只在某条路径上出现的坑。
    统一成「先定基底，再叠自定义」，两种输入的行为可预测。
    """
    settings = settings or {}
    options = options or {}

    custom = str(options.get("style_prompt") or settings.get("style_prompt") or "").strip()
    style_id = str(options.get("style_id") or settings.get("style_id") or "").strip()

    base_prompt = ""
    negative = ""
    name = ""
    sid = ""

    curated = get_curated(style_id) if style_id else None
    if curated:
        base_prompt, negative, name, sid = curated.prompt, curated.negative, curated.name, curated.id
    elif style_id:
        # 扩展库：306 条，没有反向词也没有精修说明
        try:
            style = load_library().maybe(style_id)
        except Exception:  # noqa: BLE001 - 库文件缺失不该让出图整体失败
            style = None
        if style:
            base_prompt, _lang = style.prompt("zh")
            name, sid = style.name, style.key

    if not base_prompt:
        curated = _CURATED_BY_ID[DEFAULT_PROJECT_STYLE]
        base_prompt, negative, name, sid = (
            curated.prompt,
            curated.negative,
            curated.name,
            curated.id,
        )

    if custom:
        return {
            "id": sid,
            "name": f"{name} + 自定义",
            "prompt": f"{base_prompt}, {custom}",
            "negative": negative,
            "source": "custom",
        }

    return {
        "id": sid,
        "name": name,
        "prompt": base_prompt,
        "negative": negative,
        "source": "curated" if get_curated(sid) else "library",
    }


def compose_prompt(scene_prompt: str, style_prompt: str) -> str:
    """画风前缀 + 主体描述。画风在前（模型对开头风格词更敏感）。"""
    scene = (scene_prompt or "").strip().rstrip("，,。. ")
    style = (style_prompt or "").strip().rstrip("，,。. ")
    if not style:
        return scene
    if not scene:
        return style
    return f"{style}, {scene}"


def already_styled(prompt: str, style_prompt: str, *, probe: int = 40) -> bool:
    """判断提示词里是否已经带了这段画风前缀。

    用途：分镜规划阶段（planner）可能已经把画风写进 `image_prompt`。
    出图阶段如果无脑再拼一次，提示词里会出现两段相同的风格描述 ——
    模型会加重它，画面风格过冲（实测过：色彩会明显偏灰、材质过锐）。

    只比前 40 个字符：完整比对会因为标点/分隔符差异误判，
    而前 40 字符足够区分不同风格。
    """
    head = (style_prompt or "").strip()[:probe]
    if not head:
        return False
    return head in (prompt or "")
