"""从 Wikimedia Commons 抓取免版税音效。

## 为什么走这条路

* 本地音效库是空的（`sfx/` 0 个）
* 程序化合成被否 —— 纯正弦/噪声听起来就是电子，和写实题材不搭（这条已试过）
* 即梦 CLI 没有音频生成能力（8 个生成器全是图/视频）
* MiniMax / ElevenLabs 的音效生成需要账号与额度

**所以最实际的是抓现成录音。** Wikimedia Commons 有大量真实录音，
且许可证明确（CC0 / 公共领域 / CC-BY），商用风险最低。

## 许可证策略

只接受这几种（其余一律跳过）：

| 许可证 | 能不能商用 | 要不要署名 |
|---|---|---|
| CC0 / Public domain | ✅ | ❌ |
| CC BY 2.0 / 3.0 / 4.0 | ✅ | ✅ 需署名 |

**刻意排除 CC BY-SA** —— "相同方式共享"对视频二创的传染范围有争议，
不值得为几个音效冒这个不确定性。

## 结果怎么用

下载后统一转 44.1 kHz 单声道 wav，按类别放进 `sfx/<类别>/`，
并写进 `MANIFEST.json` 的 `sfx` 段（含许可证与来源，便于日后核对）。

运行：
  PYTHONUTF8=1 ./.venv/Scripts/python.exe scripts/fetch_sfx.py
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autodrama.core import paths

RES = paths.OUTPUT_ROOT.parent / "resources"
SFX_DIR = RES / "sfx"
API = "https://commons.wikimedia.org/w/api.php"
UA = "AiDramaSFXFetcher/1.0 (local production use)"

#: 类别 → 搜索词。按"解说漫剧真正会用到的场景"选，不求多。
CATEGORIES: dict[str, list[str]] = {
    "door": ["door close", "door open", "door slam"],
    "footsteps": ["footsteps walking", "footsteps stairs"],
    "glass": ["glass breaking", "glass shatter"],
    "clock": ["clock ticking", "alarm clock"],
    "heartbeat": ["heartbeat"],
    "thunder": ["thunder", "thunderstorm"],
    "rain": ["rain ambience", "rain on window"],
    "paper": ["paper rustle", "paper turning"],
    "phone": ["telephone ring", "phone dial"],
    "tape": ["cassette tape", "tape recorder"],
    "lock": ["key turning lock", "door lock"],
    "wind": ["wind whoosh", "wind gust"],
}

#: 只收这些许可证
OK_LICENSE = ("cc0", "public domain", "pd", "cc by 2", "cc by 3", "cc by 4")
#: 明确排除
BAD_LICENSE = ("sa", "nc", "nd")


def api(params: dict) -> dict:
    params = {**params, "format": "json", "origin": "*"}
    url = f"{API}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def search(term: str, limit: int = 8) -> list[str]:
    try:
        d = api({"action": "query", "list": "search",
                 "srsearch": f"{term} filetype:audio",
                 "srnamespace": "6", "srlimit": str(limit)})
    except Exception as exc:  # noqa: BLE001
        print(f"    搜索失败 {term}: {type(exc).__name__}")
        return []
    return [r["title"] for r in d.get("query", {}).get("search", [])]


def info(titles: list[str]) -> list[dict]:
    if not titles:
        return []
    try:
        d = api({"action": "query", "titles": "|".join(titles),
                 "prop": "imageinfo",
                 "iiprop": "url|extmetadata|size|mime"})
    except Exception as exc:  # noqa: BLE001
        print(f"    取详情失败: {type(exc).__name__}")
        return []
    out = []
    for page in (d.get("query", {}).get("pages") or {}).values():
        ii = (page.get("imageinfo") or [{}])[0]
        meta = ii.get("extmetadata") or {}
        lic = str((meta.get("LicenseShortName") or {}).get("value") or "").strip()
        artist = str((meta.get("Artist") or {}).get("value") or "").strip()
        out.append({
            "title": page.get("title", ""),
            "url": ii.get("url", ""),
            "mime": ii.get("mime", ""),
            "size": ii.get("size", 0),
            "license": lic,
            "artist": artist[:80],
        })
    return out


#: 每个类别在标题里至少命中的一个词
_TITLE_KEYS: dict[str, tuple[str, ...]] = {
    "door": ("door", "gate"),
    "footsteps": ("footstep", "steps", "walking", "gravel"),
    "glass": ("glass", "shatter", "break"),
    "clock": ("clock", "tick"),
    "heartbeat": ("heart", "pulse"),
    "thunder": ("thunder", "storm"),
    "rain": ("rain", "drizzle"),
    "paper": ("paper", "page", "rustle"),
    "phone": ("phone", "telephone", "ring"),
    "tape": ("tape", "cassette", "recorder"),
    "lock": ("lock", "key", "latch"),
    "wind": ("wind", "gust", "whoosh"),
}


def _title_keys(cat: str) -> tuple[str, ...]:
    return _TITLE_KEYS.get(cat, ())


def duration_ok(path: Path, lo: float = 0.15, hi: float = 12.0) -> bool:
    """音效一般是短促的；超过 12 秒多半是音乐或环境长音，不适合当打点音效。"""
    p = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, timeout=60,
    )
    try:
        d = float(p.stdout.strip())
    except ValueError:
        return False
    return lo <= d <= hi


def license_ok(lic: str) -> bool:
    low = lic.lower()
    if not low:
        return False
    if any(b in low for b in BAD_LICENSE):
        return False
    return any(k in low for k in OK_LICENSE)


def download(url: str, dst: Path) -> bool:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".src")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=90) as r:
            tmp.write_bytes(r.read())
    except Exception as exc:  # noqa: BLE001
        print(f"    下载失败: {type(exc).__name__}: {exc}")
        return False
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-i", str(tmp), "-ac", "1", "-ar", "44100",
         "-c:a", "pcm_s16le", str(dst)],
        capture_output=True, text=True, timeout=300,
    )
    tmp.unlink(missing_ok=True)
    return proc.returncode == 0 and dst.exists() and dst.stat().st_size > 2000


def main() -> int:
    SFX_DIR.mkdir(parents=True, exist_ok=True)
    manifest_path = RES / "MANIFEST.json"
    man = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    got = man.setdefault("sfx", [])

    total = 0
    for cat, terms in CATEGORIES.items():
        print(f"\n=== {cat} ===")
        (SFX_DIR / cat).mkdir(parents=True, exist_ok=True)
        candidates: list[dict] = []
        for t in terms:
            titles = search(t)
            candidates.extend(info(titles))
            time.sleep(0.4)
            if len(candidates) >= 6:
                break

        seen: set[str] = set()
        taken = 0
        for c in candidates:
            if taken >= 2 or not c["url"] or c["title"] in seen:
                continue
            seen.add(c["title"])
            if not license_ok(c["license"]):
                print(f"  ✗ 跳过（{c['license'] or '未知'}）{c['title'][:40]}")
                continue
            if c["size"] and c["size"] > 8_000_000:
                print(f"  ✗ 跳过（{c['size']//1024//1024}MB 过大）{c['title'][:40]}")
                continue
            # ★ 标题必须真的对得上 —— Commons 搜索结果很杂，
            #   搜 "door close" 会返回一首叫 Slum Canto 的曲子（209 秒）。
            low_title = c["title"].lower()
            if not any(kw in low_title for kw in _title_keys(cat)):
                print(f"  ✗ 跳过（标题不符）{c['title'][:40]}")
                continue
            name = Path(urllib.parse.unquote(c["title"])).stem
            safe = "".join(ch for ch in name if ch.isalnum() or ch in " -_")[:40].strip()
            dst = SFX_DIR / cat / f"{safe}.wav"
            if not download(c["url"], dst):
                continue
            if not duration_ok(dst):
                print(f"  ✗ 丢弃（时长不在 0.15–12s）{safe[:30]}")
                dst.unlink(missing_ok=True)
                continue
            got.append({
                "file": str(dst.relative_to(RES)), "category": cat,
                "title": c["title"], "license": c["license"],
                "artist": c["artist"], "source": c["url"],
            })
            print(f"  ✅ {safe[:36]:38} [{c['license']}]")
            taken += 1
            total += 1
        if not taken:
            print("  （本类无合规结果）")

    man["notes"] = {**man.get("notes", {}),
                    "sfx_license": "只收 CC0 / 公共领域 / CC-BY；刻意排除 CC-BY-SA 与 NC/ND。"}
    manifest_path.write_text(json.dumps(man, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n共下载 {total} 个音效 → {SFX_DIR}")
    print(f"清单已更新: {manifest_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
