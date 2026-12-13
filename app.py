#!/usr/bin/env python3
"""seekie-rewrite 桌面入口：本地 HTTP+SSE 服务 + pywebview 窗口（Linux 优先 qt 后端）。

用法：
    python3 app.py                  # 打开桌面窗口
    python3 app.py --server-only    # 仅启动本地服务（无头调试/测试）
    python3 app.py --server-only --port 8765 --config-dir ~/.config/seekie-rewrite
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading

from seekie_rewrite.server import make_server
from seekie_rewrite.store import Store, default_config_dir

WINDOW_TITLE = "seekie-rewrite — LLM重写工具 · 文本润色与智能重写助手"


def _pick_gui() -> str | None:
    """Linux 下优先 qt (PyQt6-WebEngine) 后端。

    Qt 平台插件初始化失败时进程会直接 abort（Python 的 try/except 兜不住），
    因此先在子进程里探测 QApplication 能否创建，失败再回退到 gtk 后端；
    也可用环境变量 SEEKIE_GUI 强制指定（如 qt / gtk）。
    """
    forced = os.environ.get("SEEKIE_GUI")
    if forced:
        return forced
    if not sys.platform.startswith("linux"):
        return "qt"
    probe = (
        "from PyQt6.QtWidgets import QApplication\n"
        "app = QApplication([])\n"
        "print('QT_OK', flush=True)\n"
    )
    try:
        r = subprocess.run(
            [sys.executable, "-c", probe],
            timeout=20,
            capture_output=True,
            text=True,
        )
        if r.returncode == 0 and "QT_OK" in r.stdout:
            return "qt"
    except Exception:
        pass
    try:
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("WebKit2", "4.1")
        return "gtk"
    except Exception:
        return None  # 交给 pywebview 默认选择


def main() -> None:
    parser = argparse.ArgumentParser(prog="seekie-rewrite", description="桌面端文本润色与智能重写工具")
    parser.add_argument("--server-only", action="store_true", help="仅启动本地 HTTP 服务，不打开窗口")
    parser.add_argument("--host", default="127.0.0.1", help="服务监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=0, help="服务端口（默认 0 = 自动分配空闲端口）")
    parser.add_argument("--config-dir", default=None, help="配置目录（默认 ~/.config/seekie-rewrite）")
    parser.add_argument("--debug", action="store_true", help="打开 pywebview 调试工具")
    args = parser.parse_args()

    config_dir = args.config_dir or default_config_dir()
    store = Store(config_dir)
    cfg = store.load_config()

    server = make_server(store, host=args.host, port=args.port)
    host, port = server.server_address[:2]
    base_url = f"http://{host}:{port}"
    thread = threading.Thread(target=server.serve_forever, name="seekie-rewrite-http", daemon=True)
    thread.start()
    print(f"seekie-rewrite 服务已启动：{base_url}（配置目录：{store.dir}）", flush=True)

    if args.server_only:
        try:
            thread.join()
        except KeyboardInterrupt:
            pass
        finally:
            server.shutdown()
            server.server_close()
        return

    import webview  # Linux 下优先 qt（PyQt6-WebEngine）后端

    win_cfg = cfg.get("window") or {}
    width = int(win_cfg.get("width") or 1440)
    height = int(win_cfg.get("height") or 860)

    window = webview.create_window(
        title=WINDOW_TITLE,
        url=base_url,
        width=width,
        height=height,
        min_size=(980, 640),
        background_color="#EDEAF4",
    )

    def _on_resized(*a) -> None:
        try:
            w, h = window.width, window.height
            x = y = None
            try:
                x, y = window.x, window.y
            except Exception:
                pass
            if w and h:
                store.update_window(int(w), int(h), x, y)
        except Exception:
            pass

    try:
        window.events.resized += _on_resized
    except Exception:
        pass

    gui = _pick_gui()
    print(f"seekie-rewrite 使用 GUI 后端：{gui or '（pywebview 默认）'}", flush=True)
    try:
        if gui:
            webview.start(gui=gui, debug=args.debug)
        else:
            webview.start(debug=args.debug)
    except Exception:
        webview.start(debug=args.debug)
    finally:
        _on_resized()
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
