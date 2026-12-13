#!/usr/bin/env python3
"""生成一份约 10 万字的长篇测试稿（合成文本，无版权问题）。

## 用途

验证分卷分析在**真实 LLM** 下的表现：切点、跨卷连贯、角色归并、耗时与 token 消耗。
用真小说做测试有版权顾虑，用自己的稿子又凑不出 10 万字，
所以这里用模板生成：结构（章节 / 场景 / 对白 / 旁白）是真的，内容是可重复的。

## 为什么要「有变化」而不是复制粘贴同一段

如果每一章都是同一段文字，LLM 会为每章生成几乎相同的场景，
分卷测试就变成了「同一件事做 8 遍」—— 测不出角色归并、场所漂移这类问题。
所以这里轮换人物、场所、动作与章事件，让 8 个卷里出现的角色是同几个人、
场所是同一组，这样合并逻辑才有东西可测。

用法：
    python scripts/make_synthetic_novel.py --chars 100000 --out /tmp/novel.md
"""

from __future__ import annotations

import argparse
import random
from pathlib import Path

CHARACTERS = [
    ("许凯文", "三十出头，西装永远笔挺，笑起来眼睛不动"),
    ("林默", "二十七岁，审计师，习惯把话咽回去半句"),
    ("周婉", "医院夜班护士，说话快，心软"),
    ("陈九", "老城区中介，什么门都能开"),
    ("老赵", "看门人，六十七岁，认人不认卡"),
    ("沈亦然", "律师，语速慢，从不给明确答复"),
]

LOCATIONS = [
    ("第七人民医院", "招牌只剩半边亮着，走廊尽头有一盏灯永远在闪"),
    ("老城区天台", "水箱生锈，晾衣绳上挂着没人收的白衬衫"),
    ("江边仓库", "铁皮屋顶，风一大就整片响"),
    ("许凯文的办公室", "二十七层，落地窗对着江，桌上只有一张黑卡"),
]

TIMES = ["雨夜", "凌晨四点", "午后", "黄昏", "停电的深夜", "起雾的清晨"]

#: 25 个章事件 —— 覆盖「开场 / 调查 / 冲突 / 反转 / 收束」的完整弧线
CHAPTER_EVENTS = [
    "一张纯黑的硬卡片被塞进他的外套口袋",
    "他在医院档案室找到一份被抽走的病历",
    "天台上的白衬衫不见了，晾衣绳被割断",
    "陈九带他走了一条不在图纸上的通道",
    "老赵说那天夜里没人进出，但监控少了两小时",
    "周婉承认她替人改过一次值班表",
    "许凯文第一次主动约他见面",
    "黑卡背面出现了一行新的烫金数字",
    "仓库里多出一批不该存在的箱子",
    "沈亦然把一份协议推过来，只让他签名字",
    "他在江边听见有人喊自己的旧名字",
    "停电报修单上的签名是三个月前的",
    "林默发现自己被写进了别人的陈述里",
    "许凯文办公室的落地窗上有一道新的裂痕",
    "周婉给他一支录音笔，说只听一次",
    "老城区那栋楼在夜里被拆了半边",
    "他收到一张自己家的照片，拍摄时间是明天",
    "陈九失踪，手机留在仓库门口",
    "沈亦然承认协议里有一页是他自己加的",
    "医院地下一层的灯突然全亮了",
    "他在档案里翻到自己的死亡记录",
    "许凯文把黑卡收回去，说游戏结束",
    "周婉辞职，留下一封只写了地址的信",
    "天台上的水箱被人打开，里面是空的",
    "他把卡放回口袋，走进雨里",
]

ACTIONS = [
    "他把手插进外套口袋，指尖碰到硬物的边角",
    "她抬头看了一眼墙上的钟，秒针卡在两格之间",
    "他停在走廊尽头，听见自己的呼吸声太响",
    "有人在他身后关上门，没有出声",
    "他掏出手机，屏幕上是三通未接",
    "她把手里的纸捏出一道折痕",
    "他数了数楼层，发现少了一层",
    "窗外的雨忽然停了",
    "他把卡翻过来，又翻回去",
    "她低声说了一句，然后摇头",
]

LINES = [
    ("你知道地址的。", "这句话说得像在下判决"),
    ("我只是按流程做。", "语气平得没有起伏"),
    ("那天夜里我在值班。", "说得太快，像背过"),
    ("别问我，我只是开门的人。", "手一直没离开门把手"),
    ("这份协议你看过第三页吗？", "问完就低头喝茶"),
    ("你现在走还来得及。", "说完自己先笑了"),
    ("我不想再改一次表了。", "声音有点抖"),
    ("卡是谁给你的？", "问完盯着他的脸"),
]


def build(chars: int, seed: int = 20261214) -> str:
    rng = random.Random(seed)
    out: list[str] = []
    total = 0
    chapter = 0

    while total < chars:
        chapter += 1
        event = CHAPTER_EVENTS[(chapter - 1) % len(CHAPTER_EVENTS)]
        out.append(f"第{chapter}章 {event[:12]}\n\n")
        total += len(out[-1])

        # 每章 5 场，每场约 800 字
        for scene in range(1, 6):
            who, who_desc = CHARACTERS[(chapter + scene) % len(CHARACTERS)]
            other, other_desc = CHARACTERS[(chapter + scene + 2) % len(CHARACTERS)]
            place, place_desc = LOCATIONS[(chapter + scene) % len(LOCATIONS)]
            when = TIMES[(chapter + scene) % len(TIMES)]
            out.append(f"{scene}．{place}\n\n")
            out.append(
                f"{when}，{place}。{place_desc}。{who_desc}的{who}站在门内侧，"
                f"手里没有伞，肩上湿了一片。这一晚他为{event}而来。\n\n"
            )
            for beat in range(3):
                out.append(f"{rng.choice(ACTIONS)}。")
            out.append("\n\n")

            line, tone = LINES[(chapter + scene + beat) % len(LINES)]
            out.append(f"「{line}」{other}说，{tone}。\n\n")
            out.append(
                f"{who}没有立刻回答。他看着{place}那道门缝，"
                f"想起{other_desc}—— 那是个连谎都懒得编的人。"
                f"于是他问：「如果我不签呢？」\n\n"
            )

            line2, tone2 = LINES[(chapter + scene + beat + 3) % len(LINES)]
            out.append(f"「{line2}」{other}说，{tone2}。\n\n")
            out.append(
                f"雨声从窗缝里挤进来。{who}终于把外套脱了，叠好放在桌角，"
                f"动作慢得像在给自己留退路。他知道这一夜不会有人替他说话，"
                f"也知道{place}这个地方从来不留证据。\n\n"
            )
            total += sum(len(x) for x in out[-8:])

    return "".join(out)


def main() -> None:
    parser = argparse.ArgumentParser(description="生成合成长篇测试稿")
    parser.add_argument("--chars", type=int, default=100000)
    parser.add_argument("--out", default="novel.md")
    parser.add_argument("--seed", type=int, default=20261214)
    args = parser.parse_args()

    text = build(args.chars, args.seed)
    path = Path(args.out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    chapters = text.count("\n第") + 1
    print(f"已生成 {len(text)} 字 / {chapters} 章 / {path}")


if __name__ == "__main__":
    main()
