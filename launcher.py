"""ONEDRAMA 启动器 —— 开发态与 exe 打包态共用同一个入口。

## 它做的四件事

1. 定好项目根目录（打包后是 exe 所在目录，而不是 PyInstaller 的临时目录）
2. 建齐 config / work 骨架，首次运行不需要用户手工建目录
3. 起 uvicorn（本机 127.0.0.1，可 --host 0.0.0.0 供局域网多机访问）
4. 自动打开浏览器，并把局域网地址打出来（多机并行调试时要用）

## 不开自动重载

这个工作台跑的是分钟级任务，热重载会把执行中的任务连同数据库连接一起掐掉。
开发时自己加 --reload 也行，但默认关闭。
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path


def _frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def _home_dir() -> Path:
    """打包态：exe 所在目录；源码态：本文件所在目录。"""
    if _frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _bundled_dir() -> Path:
    """只读资源目录（打包后是 _MEIPASS，源码态等于 home）。"""
    meipass = getattr(sys, "_MEIPASS", None)
    return Path(meipass) if meipass else _home_dir()


def bootstrap() -> Path:
    """准备目录与环境变量。返回 home 目录。"""
    home = _home_dir()
    os.environ.setdefault("ONEDRAMA_HOME", str(home))

    # 打包态：把只读资源里的 config 模板复制到可写的 exe 同级目录
    if _frozen():
        src_cfg = _bundled_dir() / "config"
        dst_cfg = home / "config"
        if src_cfg.exists():
            dst_cfg.mkdir(parents=True, exist_ok=True)
            for item in src_cfg.glob("*"):
                target = dst_cfg / item.name
                if not target.exists() and item.is_file():
                    target.write_bytes(item.read_bytes())

    (home / "config").mkdir(parents=True, exist_ok=True)
    (home / "work").mkdir(parents=True, exist_ok=True)
    (home / "work" / "voices").mkdir(parents=True, exist_ok=True)
    (home / "work" / "projects").mkdir(parents=True, exist_ok=True)
    return home


def _lan_ip() -> str | None:
    """取一个对外网卡地址，仅用于打印访问链接（不会真的发包）。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ONEDRAMA 工作台启动器")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址；0.0.0.0 可局域网访问")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    parser.add_argument("--reload", action="store_true", help="开发用热重载（会中断执行中的任务）")
    args = parser.parse_args(argv)

    home = bootstrap()

    # 业务代码以「源码数据目录」形式随包分发（见 onedrama.spec 的说明），
    # 运行时把它的父目录加进 sys.path 就能 import。
    if _frozen():
        bundled = _bundled_dir()
        # onedir: exe/_internal/autodrama；onefile: _MEIPASS/autodrama
        candidates = [bundled, bundled / "_internal", home / "_internal"]
        for candidate in candidates:
            if (candidate / "autodrama").is_dir():
                if str(candidate) not in sys.path:
                    sys.path.insert(0, str(candidate))
                break
    elif str(home) not in sys.path:
        sys.path.insert(0, str(home))

    url = f"http://{'127.0.0.1' if args.host == '0.0.0.0' else args.host}:{args.port}"

    print("=" * 64)
    print(" ONEDRAMA · AI 解说漫工作台")
    print("=" * 64)
    print(f" 工作目录: {home}")
    print(f" 本机访问: {url}")
    if args.host == "0.0.0.0":
        lan = _lan_ip()
        if lan:
            print(f" 局域网  : http://{lan}:{args.port}  （其他机器可直接打开）")
    print(" 关闭此窗口即停止服务")
    print("=" * 64, flush=True)

    # 延迟开浏览器：uvicorn 起监听需要一两秒，开太早会看到连接被拒
    if not args.no_browser:
        def _open_later() -> None:
            time.sleep(1.6)
            try:
                webbrowser.open(url)
            except Exception:  # noqa: BLE001 - 打不开浏览器不该影响服务
                pass

        threading.Thread(target=_open_later, daemon=True).start()

    import uvicorn

    # ★ 直接传 app 对象而不是 "module:app" 字符串：
    #   打包后模块在 PyInstaller 的 pyz 里，字符串导入依赖 sys.path 恰好正确，
    #   一旦不对就是启动即崩且报错含糊（踩过）。对象导入是静态可见的。
    if args.reload:
        target: object = "autodrama.api.app:app"
    else:
        from autodrama.api.app import app as fastapi_app

        target = fastapi_app

    try:
        uvicorn.run(
            target,
            host=args.host,
            port=args.port,
            reload=args.reload,
            log_level="info",
        )
    except KeyboardInterrupt:
        print("\n已停止")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
