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
import shutil
import subprocess
import sys
import threading

from pathlib import Path

from .server import make_server
from .store import Store, default_config_dir

WINDOW_TITLE = "seekie-rewrite — LLM重写工具 · 文本润色与智能重写助手"
APP_ID = "seekie-rewrite"  # 与 .desktop 文件名（去扩展名）及图标名一致，KDE/GNOME 据此匹配窗口图标与任务栏分组


def _icon_path() -> str | None:
    """窗口/程序图标路径：优先包内 assets/logo.png（随 pip 安装），回退仓库 doc/logo.png。"""
    candidates = [
        Path(__file__).resolve().parent / "assets" / "logo.png",
        Path(__file__).resolve().parent.parent / "doc" / "logo.png",
    ]
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def _set_app_identity(gui: str | None) -> None:
    """让窗口管理器认出本应用：设置 Wayland app_id 与 X11 WM_CLASS。

    - Qt：setDesktopFileName 决定 Wayland app_id（KDE 任务栏据此匹配 .desktop 图标/分组），
      setApplicationName 决定 X11 WM_CLASS 实例名；
    - GTK：set_prgname 决定 WM_CLASS 实例名。
    不设置时窗口身份退化为 python3 等默认值，KDE 任务栏会把多个 pywebview 程序
    合并成同一图标。.desktop 中的 StartupWMClass=seekie-rewrite 与之对应
    （KDE 匹配时大小写不敏感）。须在 webview.start() 创建 QApplication 之前调用；
    实测 Qt 在构造 QApplication 时不会覆盖预设值（argv[0] 仅在未预设时才生效）。
    """
    if gui in (None, "qt"):
        try:
            from PyQt6.QtGui import QGuiApplication

            QGuiApplication.setApplicationName(APP_ID)
            QGuiApplication.setApplicationDisplayName(APP_ID)
            QGuiApplication.setDesktopFileName(APP_ID)
        except Exception:
            pass
    if gui in (None, "gtk"):
        try:
            import gi

            gi.require_version("GLib", "2.0")
            from gi.repository import GLib

            GLib.set_prgname(APP_ID)
            GLib.set_application_name(APP_ID)
        except Exception:
            pass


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


def _patch_qt_mouse_selection() -> bool:
    """绕过 pywebview Qt 后端吞掉鼠标事件的 bug，恢复文本拖选。

    pywebview 的 BrowserView.WebView 重写了 mousePressEvent/mouseMoveEvent
    只用于无边框窗口拖动，既不调用父类（QWebEngineView）实现，导致左键按下/
    拖动永远到不了网页引擎，卡片文字无法用鼠标左键选择。补丁保留无边框拖动
    行为，其余情况转发给父类。重复调用只打一次补丁。
    """
    try:
        from webview.platforms.qt import BrowserView
    except Exception:
        return False
    cls = BrowserView.WebView
    if getattr(cls, "_seekie_mouse_patched", False):
        return True

    try:
        from PyQt6.QtCore import Qt

        left_button = Qt.MouseButton.LeftButton
    except Exception:
        try:
            from PyQt6.QtCore import Qt

            left_button = Qt.LeftButton
        except Exception:
            left_button = 1

    def _is_left(btn) -> bool:
        try:
            if btn == left_button:
                return True
        except Exception:
            pass
        try:
            return int(getattr(btn, "value", btn)) == 1
        except Exception:
            return False

    def _buttons_value(event) -> int:
        try:
            b = event.buttons()
            return int(getattr(b, "value", b))
        except Exception:
            return 0

    def _parent(self):
        m = getattr(self, "parent", None)
        if callable(m):
            try:
                return m()
            except Exception:
                return None
        return None

    def mousePressEvent(self, event):
        try:
            if _is_left(event.button()):
                parent = _parent(self)
                if parent is not None:
                    self.drag_pos = event.globalPos() - parent.frameGeometry().topLeft()
        except Exception:
            pass
        base = cls.__mro__[1] if len(cls.__mro__) > 1 else object
        handler = getattr(base, "mousePressEvent", None)
        if handler is not None:
            return handler(self, event)
        return None

    def mouseMoveEvent(self, event):
        try:
            parent = _parent(self)
            if (
                parent is not None
                and getattr(parent, "frameless", False)
                and getattr(parent, "easy_drag", False)
                and _buttons_value(event) == 1
            ):
                parent.move(event.globalPos() - self.drag_pos)
                return None
        except Exception:
            pass
        base = cls.__mro__[1] if len(cls.__mro__) > 1 else object
        handler = getattr(base, "mouseMoveEvent", None)
        if handler is not None:
            return handler(self, event)
        return None

    cls.mousePressEvent = mousePressEvent
    cls.mouseMoveEvent = mouseMoveEvent
    cls._seekie_mouse_patched = True
    return True


def _bfs_find(root, predicate, max_depth: int = 6):
    """在原生控件树里 BFS 找满足 predicate 的对象（兼容 Qt children() 与 GTK get_children()/get_child()）。"""
    seen: set[int] = set()
    queue: list[tuple[object, int]] = [(root, 0)]
    while queue:
        obj, depth = queue.pop(0)
        if obj is None or id(obj) in seen:
            continue
        seen.add(id(obj))
        try:
            if predicate(obj):
                return obj
        except Exception:
            pass
        if depth >= max_depth:
            continue
        children: list = []
        webview_child = getattr(obj, "webview", None)
        if webview_child is not None:
            children.append(webview_child)
        for meth in ("children", "get_children"):
            m = getattr(obj, meth, None)
            if callable(m):
                try:
                    children.extend(list(m() or []))
                except Exception:
                    pass
        m = getattr(obj, "get_child", None)
        if callable(m):
            try:
                child = m()
                if child is not None:
                    children.append(child)
            except Exception:
                pass
        queue.extend((c, depth + 1) for c in children)
    return None


_QT_DEVTOOLS_CONTROLLER_CLS = None


def _qt_devtools_controller_cls():
    """创建 DevTools 控制器类（QObject + 信号），类缓存避免重复定义。

    控制器必须生活在 GUI 线程：toggle_requested 在桥接线程 emit 后，
    _dispatch 由 Qt 排队到控制器所属线程（GUI 线程）执行。
    """
    global _QT_DEVTOOLS_CONTROLLER_CLS
    if _QT_DEVTOOLS_CONTROLLER_CLS is None:
        from PyQt6.QtCore import QObject, pyqtSignal

        class _QtDevToolsController(QObject):
            toggle_requested = pyqtSignal()

            def __init__(self):
                super().__init__()
                self.on_toggle = None

            def _dispatch(self):
                if self.on_toggle is not None:
                    self.on_toggle()

        _QT_DEVTOOLS_CONTROLLER_CLS = _QtDevToolsController
    return _QT_DEVTOOLS_CONTROLLER_CLS


class SeekieApi:
    """暴露给前端的 pywebview js_api（Ctrl+Shift+I / F12 打开开发者工具）。"""

    def __init__(self):
        self.window = None
        self._dev_open = False
        self._qt_dev_view = None
        self._qt_dev_page = None
        self._qt_main_page = None
        self._qt_controller = None  # GUI 线程控制器：桥接线程经信号排队在此切换 DevTools

    def toggle_devtools(self) -> dict:
        try:
            if self._running_qt_app() is not None and self._looks_like_qt_native():
                # Qt 后端：js_api 回调跑在 pywebview 桥接线程上，若直接在这里创建
                # QWebEngineView/QWebEnginePage（父对象在 GUI 线程）会报 "Cannot
                # create children for a parent that is in a different thread"，
                # 随后 Chromium 在非 UI 线程被调用直接崩溃。改经 GUI 线程上的
                # 控制器信号排队执行切换（见 ensure_qt_devtools_controller）。
                ctrl = self.ensure_qt_devtools_controller(self._running_qt_app())
                if ctrl is None:
                    return {"ok": False, "error": "DevTools 控制器初始化失败"}
                ctrl.toggle_requested.emit()
                return {"ok": True, "backend": "qt"}
            backend = self._toggle()
            return {"ok": True, "backend": backend}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    @staticmethod
    def _running_qt_app():
        """Qt 后端已在运行时返回 QCoreApplication 实例，否则 None（GTK/无 Qt 时）。"""
        try:
            from PyQt6.QtCore import QCoreApplication

            return QCoreApplication.instance()
        except Exception:
            return None

    def _looks_like_qt_native(self) -> bool:
        """只读探测原生窗口树中是否存在 Qt WebView（带 page() 的对象），不创建任何对象。"""
        if self.window is None:
            return False
        native = getattr(self.window, "native", None)
        if native is None:
            return False
        try:
            return _bfs_find(native, lambda o: callable(getattr(o, "page", None))) is not None
        except Exception:
            return False

    def ensure_qt_devtools_controller(self, app=None):
        """确保存在绑定在 GUI 线程上的 DevTools 控制器并返回它。

        启动阶段（QApplication 尚不存在）由主线程预创建；若在桥接线程创建，
        则 moveToThread 到 GUI 线程。失败返回 None，调用方报错而不是回退同步执行
        （同步执行在桥接线程上会直接崩溃进程）。
        """
        if self._qt_controller is not None:
            return self._qt_controller
        try:
            ctrl = _qt_devtools_controller_cls()()
            ctrl.on_toggle = self._toggle_qt_from_gui_thread
            ctrl.toggle_requested.connect(ctrl._dispatch)
            if app is not None:
                from PyQt6.QtCore import QThread

                if QThread.currentThread() is not app.thread():
                    ctrl.moveToThread(app.thread())
            self._qt_controller = ctrl
            return ctrl
        except Exception:
            return None

    def _toggle_qt_from_gui_thread(self) -> None:
        """在 GUI 线程执行的 Qt DevTools 切换（经控制器信号排队至此）；异常只打印不外抛。"""
        try:
            if self.window is None:
                raise RuntimeError("窗口尚未创建")
            native = getattr(self.window, "native", None)
            if native is None:
                raise RuntimeError("无法获取原生窗口对象")
            qt_view = _bfs_find(native, lambda o: callable(getattr(o, "page", None)))
            if qt_view is None:
                raise RuntimeError("未找到 Qt WebView")
            self._toggle_qt(qt_view)
        except Exception as e:
            print(f"seekie-rewrite: 切换开发者工具失败：{e}", file=sys.stderr, flush=True)

    # --- 原生剪贴板 ---
    # 不用前端 navigator.clipboard：pywebview Qt 后端在权限回调里给
    # setFeaturePermission 传 int 而非枚举，会直接抛 TypeError 导致复制/粘贴失败。
    # 改由 Python 侧走 GUI 后端原生剪贴板，前端经 js_api 调用。
    def clipboard_write(self, text) -> dict:
        try:
            return {"ok": bool(self._clipboard_write(str(text or "")))}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def clipboard_read(self) -> dict:
        try:
            text = self._clipboard_read()
            return {"ok": text is not None, "text": text or ""}
        except Exception as e:
            return {"ok": False, "error": str(e), "text": ""}

    def _clipboard_write(self, text: str) -> bool:
        for fn in (self._clipboard_write_qt, self._clipboard_write_gtk):
            try:
                if fn(text):
                    return True
            except Exception:
                pass
        return self._clipboard_write_subprocess(text)

    def _clipboard_read(self) -> str | None:
        for fn in (self._clipboard_read_qt, self._clipboard_read_gtk):
            try:
                text = fn()
            except Exception:
                continue
            if text is not None:
                return text
        return self._clipboard_read_subprocess()

    @staticmethod
    def _qt_clipboard():
        from PyQt6.QtWidgets import QApplication

        app = QApplication.instance()
        if app is None:
            return None
        return app.clipboard()

    def _clipboard_write_qt(self, text: str) -> bool:
        clip = self._qt_clipboard()
        if clip is None:
            return False
        clip.setText(text)
        return True

    def _clipboard_read_qt(self) -> str | None:
        clip = self._qt_clipboard()
        if clip is None:
            return None
        return clip.text()

    @staticmethod
    def _gtk_clipboard():
        import gi

        gi.require_version("Gtk", "3.0")
        from gi.repository import Gtk, Gdk

        return Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)

    def _clipboard_write_gtk(self, text: str) -> bool:
        clip = self._gtk_clipboard()
        if clip is None:
            return False
        clip.set_text(text, len(text.encode("utf-8")))
        try:
            clip.store()
        except Exception:
            pass
        return True

    def _clipboard_read_gtk(self) -> str | None:
        clip = self._gtk_clipboard()
        if clip is None:
            return None
        return clip.wait_for_text()

    @staticmethod
    def _clipboard_write_subprocess(text: str) -> bool:
        candidates = []
        if os.environ.get("WAYLAND_DISPLAY"):
            candidates.append(["wl-copy"])
        candidates += [["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]]
        for cmd in candidates:
            if not shutil.which(cmd[0]):
                continue
            try:
                r = subprocess.run(cmd, input=text, capture_output=True, text=True, timeout=10)
                if r.returncode == 0:
                    return True
            except Exception:
                continue
        return False

    @staticmethod
    def _clipboard_read_subprocess() -> str | None:
        candidates = []
        if os.environ.get("WAYLAND_DISPLAY"):
            candidates.append(["wl-paste", "--no-newline"])
        candidates += [
            ["xclip", "-selection", "clipboard", "-o"],
            ["xsel", "--clipboard", "--output"],
        ]
        for cmd in candidates:
            if not shutil.which(cmd[0]):
                continue
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
                if r.returncode == 0:
                    return r.stdout
            except Exception:
                continue
        return None

    def _toggle(self) -> str:
        if self.window is None:
            raise RuntimeError("窗口尚未创建")
        native = getattr(self.window, "native", None)
        if native is None:
            raise RuntimeError("无法获取原生窗口对象")
        qt_view = _bfs_find(native, lambda o: callable(getattr(o, "page", None)))
        if qt_view is not None:
            return self._toggle_qt(qt_view)
        gtk_view = _bfs_find(native, lambda o: callable(getattr(o, "get_inspector", None)))
        if gtk_view is not None:
            return self._toggle_gtk(gtk_view)
        raise RuntimeError("当前 GUI 后端不支持开发者工具")

    # 仅限 GUI 线程调用：pywebview 桥接线程直调会跨线程创建 QWebEngine 对象导致崩溃
    # （见 toggle_devtools / _toggle_qt_from_gui_thread）
    def _toggle_qt(self, view) -> str:
        main_page = view.page()
        if self._qt_dev_view is None:
            try:
                from PyQt6.QtWebEngineWidgets import QWebEngineView
            except Exception:
                from qtpy.QtWebEngineWidgets import QWebEngineView
            try:
                from PyQt6.QtWebEngineCore import QWebEnginePage
            except Exception:
                try:
                    from PyQt6.QtWebEngineWidgets import QWebEnginePage
                except Exception:
                    from qtpy.QtWebEngineWidgets import QWebEnginePage

            profile = None
            try:
                profile = main_page.profile()
            except Exception:
                profile = None
            dev_page = None
            last_err: Exception | None = None
            for args in ((profile, view), (view,), (profile,), ()):
                if any(a is None for a in args):
                    continue
                try:
                    dev_page = QWebEnginePage(*args)
                    break
                except Exception as e:  # 尝试下一种构造方式
                    last_err = e
            if dev_page is None:
                raise RuntimeError(f"创建开发者工具页面失败：{last_err}")
            main_page.setDevToolsPage(dev_page)
            dev_view = QWebEngineView()
            dev_view.setPage(dev_page)
            try:
                dev_view.resize(1100, 750)
                dev_view.setWindowTitle("seekie-rewrite 开发者工具")
            except Exception:
                pass
            self._qt_dev_view = dev_view
            self._qt_dev_page = dev_page
            self._qt_main_page = main_page

        if self._qt_dev_view.isVisible():
            self._qt_dev_view.hide()
            self._dev_open = False
        else:
            self._qt_dev_view.show()
            try:
                self._qt_dev_view.raise_()
            except Exception:
                pass
            self._dev_open = True
        return "qt"

    def _toggle_gtk(self, webview) -> str:
        get_settings = getattr(webview, "get_settings", None)
        if callable(get_settings):
            settings = get_settings()
            try:
                settings.set_enable_developer_extras(True)
            except Exception:
                try:
                    settings.enable_developer_extras = True
                except Exception:
                    pass
        inspector = webview.get_inspector()
        if self._dev_open:
            inspector.close()
            self._dev_open = False
        else:
            inspector.show()
            self._dev_open = True
        return "gtk"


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

    api = SeekieApi()
    window = webview.create_window(
        title=WINDOW_TITLE,
        url=base_url,
        width=width,
        height=height,
        min_size=(980, 640),
        background_color="#EDEAF4",
        js_api=api,
    )
    api.window = window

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
    if gui in (None, "qt"):
        _patch_qt_mouse_selection()  # 恢复左键拖选文字（见函数注释）
    _set_app_identity(gui)  # 窗口身份（app_id / WM_CLASS）与 .desktop 对齐，任务栏图标可区分
    if gui in (None, "qt"):
        # 在主线程（即未来的 GUI 线程）预创建 DevTools 控制器，使桥接线程的
        # toggle_devtools 只需发信号即可排队到 GUI 线程执行（见 SeekieApi.toggle_devtools）
        api.ensure_qt_devtools_controller()
    print(f"seekie-rewrite 使用 GUI 后端：{gui or '（pywebview 默认）'}", flush=True)
    icon = _icon_path()  # doc/logo.png（包内 assets/logo.png），用作窗口/任务栏图标
    attempts = []
    if gui:
        attempts.append({"gui": gui, "debug": args.debug, "icon": icon})
        attempts.append({"gui": gui, "debug": args.debug})
    attempts.append({"debug": args.debug, "icon": icon})
    attempts.append({"debug": args.debug})
    seen = set()
    try:
        for kw in attempts:
            key = tuple(sorted(kw.items()))
            if key in seen:
                continue
            seen.add(key)
            try:
                webview.start(**kw)
                break
            except TypeError:
                continue  # 个别版本 start() 无 icon 参数时退回无图标形态
            except Exception:
                if kw is attempts[-1]:
                    raise
                continue
    finally:
        _on_resized()
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
