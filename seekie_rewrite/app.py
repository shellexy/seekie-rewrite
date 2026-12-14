#!/usr/bin/env python3
"""seekie-rewrite 桌面入口：本地 HTTP+SSE 服务 + pywebview 窗口（GUI 后端走 pywebview 默认选择：Qt(PyQt6/PySide6) 优先，其次 GTK）。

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


def _loaded_qt_module(short: str):
    """返回进程内已加载的 Qt 绑定模块（PyQt6 优先，其次 PySide6），不主动导入任何绑定。

    两个绑定在同一进程中共存导入会因符号冲突直接崩溃（例如 GTK 进程里先导
    PyQt6.QtCore、后导 PySide6.QtCore），故只认 pywebview 已经选定并加载的那一个；
    尚未加载时返回 None，由调用方决定是否触发 pywebview 的平台模块来完成选择。
    """
    for prefix in ("PyQt6", "PySide6"):
        mod = sys.modules.get(f"{prefix}.{short}")
        if mod is not None:
            return mod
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
        # 只用 pywebview 已选定并加载的绑定设置身份（见 _loaded_qt_module）；
        # 尚未加载时先导入 pywebview 的 qt 平台模块触发它自己的选择，再取已加载模块。
        gui_mod = _loaded_qt_module("QtGui")
        if gui_mod is None:
            try:
                import webview.platforms.qt  # noqa: F401  触发绑定选择

                gui_mod = _loaded_qt_module("QtGui")
            except Exception:
                gui_mod = None
        qga = getattr(gui_mod, "QGuiApplication", None) if gui_mod is not None else None
        if qga is not None:
            try:
                qga.setApplicationName(APP_ID)
                qga.setApplicationDisplayName(APP_ID)
                qga.setDesktopFileName(APP_ID)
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

    # 只用 pywebview 已选定并加载的绑定取枚举（此时上方平台模块已导入），
    # 避免在本已加载另一绑定的进程里再导入 PyQt6/PySide6 导致共存崩溃。
    left_button = 1
    core = _loaded_qt_module("QtCore")
    if core is not None:
        try:
            left_button = core.Qt.MouseButton.LeftButton
        except Exception:
            try:
                left_button = core.Qt.LeftButton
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
        core = _loaded_qt_module("QtCore")
        if core is None:
            raise ImportError("QtCore 未加载（pywebview 尚未选择 Qt 后端）")
        QObject = core.QObject
        signal_cls = getattr(core, "pyqtSignal", None) or core.Signal

        class _QtDevToolsController(QObject):
            toggle_requested = signal_cls()
            title_requested = signal_cls(str)
            save_requested = signal_cls()

            def __init__(self):
                super().__init__()
                self.on_toggle = None
                self.on_title = None
                self.on_save = None

            def _dispatch(self):
                if self.on_toggle is not None:
                    self.on_toggle()

            def _dispatch_save(self):
                if self.on_save is not None:
                    try:
                        self.on_save()
                    except Exception as e:
                        print(f"seekie-rewrite: 导出保存失败：{e}", file=sys.stderr, flush=True)

            def _dispatch_title(self, title):
                if self.on_title is not None:
                    try:
                        self.on_title(title)
                    except Exception as e:
                        print(f"seekie-rewrite: 设置窗口标题失败：{e}", file=sys.stderr, flush=True)

        _QT_DEVTOOLS_CONTROLLER_CLS = _QtDevToolsController
    return _QT_DEVTOOLS_CONTROLLER_CLS


class SeekieApi:
    """暴露给前端的 pywebview js_api（Ctrl+Shift+I / F12 打开开发者工具）。"""

    def __init__(self):
        # 私有命名：pywebview 注入时遍历 js_api 的公开属性寻找可暴露函数，公开的
        # window 会让它递归进原生窗口对象图（GTK 下刷 "Error while processing
        # window.native.*" ），且深挖原生对象图有风险，故用 _window。
        self._window = None
        self._dev_open = False
        self._qt_dev_view = None
        self._qt_dev_page = None
        self._qt_main_page = None
        self._qt_controller = None  # GUI 线程控制器：桥接线程经信号排队在此切换 DevTools
        self._save_lock = threading.Lock()
        self._pending_save = None  # (text, filename, done_event)，导出保存对话框专用
        self._save_result: dict = {"ok": False, "error": "尚未保存"}

    def toggle_devtools(self) -> dict:
        try:
            # 先只读判断原生窗口是否 Qt 形态；只有 Qt 形态才探运行中的
            # QCoreApplication（GTK 进程不因此导入任何 Qt 绑定）。
            qt_like = self._looks_like_qt_native()
            app = self._running_qt_app() if qt_like else None
            if qt_like and app is not None:
                # Qt 后端：js_api 回调跑在 pywebview 桥接线程上，若直接在这里创建
                # QWebEngineView/QWebEnginePage（父对象在 GUI 线程）会报 "Cannot
                # create children for a parent that is in a different thread"，
                # 随后 Chromium 在非 UI 线程被调用直接崩溃。改经 GUI 线程上的
                # 控制器信号排队执行切换（见 ensure_qt_devtools_controller）。
                ctrl = self.ensure_qt_devtools_controller(app)
                if ctrl is None:
                    return {"ok": False, "error": "DevTools 控制器初始化失败"}
                ctrl.toggle_requested.emit()
                return {"ok": True, "backend": "qt"}
            if threading.current_thread() is not threading.main_thread():
                # pywebview 的 GTK 桥接回调跑在工作线程上（实测 tid 与主线程不同）；
                # GTK/WebKit 对象只能在主线程操作，直接在工作线程调 inspector.show()
                # 会死锁并最终 abort。经 GLib.idle_add 排队到主循环线程执行。
                if self._schedule_on_gtk_main(self._toggle_gtk_on_main_thread):
                    return {"ok": True, "backend": "gtk"}
            backend = self._toggle()
            return {"ok": True, "backend": backend}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    @staticmethod
    def _running_qt_app():
        """Qt 后端已在运行时返回 QCoreApplication 实例，否则 None。

        只认进程内已加载的绑定（即 pywebview 选定的那个），不主动导入任何
        绑定——在 GTK 进程里导入第二个 Qt 绑定会符号冲突直接崩溃进程。
        """
        core = _loaded_qt_module("QtCore")
        if core is None:
            return None
        try:
            return core.QCoreApplication.instance()
        except Exception:
            return None

    def _looks_like_qt_native(self) -> bool:
        """只读探测原生窗口树中是否存在 Qt WebView（带 page() 的对象），不创建任何对象。"""
        if self._window is None:
            return False
        native = getattr(self._window, "native", None)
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
            ctrl.on_title = self._apply_window_title
            ctrl.title_requested.connect(ctrl._dispatch_title)
            ctrl.on_save = self._do_pending_save
            ctrl.save_requested.connect(ctrl._dispatch_save)
            if app is not None:
                core = _loaded_qt_module("QtCore")
                if core is not None and core.QThread.currentThread() is not app.thread():
                    ctrl.moveToThread(app.thread())
            self._qt_controller = ctrl
            return ctrl
        except Exception:
            return None

    def set_window_title(self, title) -> dict:
        """前端同步窗口标题到原生标题栏（「会话标题 - seekie-rewrite」）。

        桥接回调在工作线程：Qt 经控制器信号排队到 GUI 线程、GTK 经 idle_add
        排队到主循环执行实际设置（见 _apply_window_title）。
        """
        try:
            text = str(title or "")
            app = self._running_qt_app()
            if app is not None:
                ctrl = self.ensure_qt_devtools_controller(app)
                if ctrl is not None:
                    ctrl.title_requested.emit(text)
                    return {"ok": True}
            if threading.current_thread() is not threading.main_thread():
                if self._schedule_on_gtk_main(lambda: self._apply_window_title(text)):
                    return {"ok": True}
            self._apply_window_title(text)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def _apply_window_title(self, text) -> None:
        """在 GUI/主线程设置原生窗口标题。"""
        try:
            if self._window is not None:
                self._window.title = str(text or "")
        except Exception as e:
            print(f"seekie-rewrite: 设置窗口标题失败：{e}", file=sys.stderr, flush=True)

    def save_export_html(self, html, filename) -> dict:
        """前端请求把导出 HTML 存盘：弹原生保存对话框并在 GUI/主线程写文件。

        pywebview 默认 ALLOW_DOWNLOADS=False，Blob 下载不会弹对话框，故走
        create_file_dialog(SAVE)。对话框须在 GUI 线程：Qt 经控制器信号、
        GTK 经 idle_add 排队执行（对话框打开期间桥接线程等待，属预期）。
        用户取消时返回 {"ok": False, "cancelled": True}。
        """
        try:
            text = str(html or "")
            name = str(filename or "seekie-rewrite.html")
            with self._save_lock:
                app = self._running_qt_app()
                if app is not None:
                    ctrl = self.ensure_qt_devtools_controller(app)
                    if ctrl is not None:
                        done = threading.Event()
                        self._pending_save = (text, name, done)
                        ctrl.save_requested.emit()
                        done.wait()
                        return self._save_result
                if threading.current_thread() is not threading.main_thread():
                    return self._call_on_gtk_main_thread(
                        lambda: self._do_save_export_html(text, name), timeout=None
                    )
                return self._do_save_export_html(text, name)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def _do_pending_save(self) -> None:
        """GUI 线程：执行待处理的保存请求并唤醒桥接线程。"""
        pending = self._pending_save
        if pending is None:
            return
        text, name, done = pending
        try:
            self._save_result = self._do_save_export_html(text, name)
        except Exception as e:  # _do_save_export_html 内部已兜底，这里仅防万一
            self._save_result = {"ok": False, "error": str(e)}
        finally:
            done.set()

    def _do_save_export_html(self, text: str, filename: str) -> dict:
        """在 GUI/主线程：弹保存对话框并写文件。"""
        try:
            if self._window is None:
                return {"ok": False, "error": "窗口尚未创建"}
            try:
                from webview import FileDialog

                dialog_type = FileDialog.SAVE
            except Exception:
                dialog_type = 30  # pywebview SAVE_DIALOG 旧值
            result = self._window.create_file_dialog(dialog_type, save_filename=filename)
            if not result:
                return {"ok": False, "cancelled": True}
            path = result[0] if isinstance(result, (tuple, list)) else result
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            return {"ok": True, "path": str(path)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def _toggle_qt_from_gui_thread(self) -> None:
        """在 GUI 线程执行的 Qt DevTools 切换（经控制器信号排队至此）；异常只打印不外抛。"""
        try:
            if self._window is None:
                raise RuntimeError("窗口尚未创建")
            native = getattr(self._window, "native", None)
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
        # 只认已加载的绑定：GTK/PySide 后端下贸然导入 PyQt6.QtWidgets 可能
        # 与已加载绑定共存冲突；未加载则视为无 Qt 剪贴板，回退 subprocess。
        widgets = _loaded_qt_module("QtWidgets")
        if widgets is None:
            return None
        app = widgets.QApplication.instance()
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
        return bool(self._call_on_gtk_main_thread(lambda: self._clipboard_write_gtk_do(text)))

    def _clipboard_write_gtk_do(self, text: str) -> bool:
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
        return self._call_on_gtk_main_thread(self._clipboard_read_gtk_do)

    def _clipboard_read_gtk_do(self) -> str | None:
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

    @staticmethod
    def _schedule_on_gtk_main(fn) -> bool:
        """把 fn 排队到 GTK 主循环线程执行（GLib.idle_add 跨线程安全）。失败返回 False。"""
        try:
            import gi

            gi.require_version("GLib", "2.0")
            from gi.repository import GLib

            GLib.idle_add(fn)
            return True
        except Exception:
            return False

    def _toggle_gtk_on_main_thread(self) -> bool:
        """在 GTK 主循环线程执行的切换（经 idle_add 排队至此）；异常只打印不外抛。"""
        try:
            self._toggle()
        except Exception as e:
            print(f"seekie-rewrite: 切换开发者工具失败：{e}", file=sys.stderr, flush=True)
        return False  # GLib 回调返回 False 表示只执行一次

    def _call_on_gtk_main_thread(self, fn, timeout: float | None = 2.0):
        """在 GTK 主线程同步执行 fn 并返回结果。

        pywebview 桥接回调在工作线程运行，Gtk 对象只能在主线程操作，故工作线程
        调用时经 idle_add 排队并等待完成（超时抛 TimeoutError 由上层回退）；
        主线程调用（如单元测试）直接执行。
        """
        if threading.current_thread() is threading.main_thread():
            return fn()
        import gi

        gi.require_version("GLib", "2.0")
        from gi.repository import GLib

        done = threading.Event()
        holder: dict = {}

        def run():
            try:
                holder["result"] = fn()
            except Exception as e:  # 透传给等待线程再抛出
                holder["error"] = e
            finally:
                done.set()
            return False

        GLib.idle_add(run)
        if timeout is None:
            done.wait()  # 无超时：用于保存对话框等需要用户交互的操作
        elif not done.wait(timeout):
            raise TimeoutError("GTK 主线程无响应，操作超时")
        if "error" in holder:
            raise holder["error"]
        return holder.get("result")

    def _toggle(self) -> str:
        if self._window is None:
            raise RuntimeError("窗口尚未创建")
        native = getattr(self._window, "native", None)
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
            # 只用已加载的绑定（真实环境 pywebview 已加载；单元测试的假模块
            # 也经 sys.modules 进入），避免在另一绑定进程里导入 PyQt6 崩溃。
            widgets_mod = _loaded_qt_module("QtWebEngineWidgets")
            if widgets_mod is None:
                try:
                    import PyQt6.QtWebEngineWidgets as widgets_mod
                except Exception:
                    import qtpy.QtWebEngineWidgets as widgets_mod
            QWebEngineView = widgets_mod.QWebEngineView
            QWebEnginePage = getattr(widgets_mod, "QWebEnginePage", None)
            if QWebEnginePage is None:
                core_mod = _loaded_qt_module("QtWebEngineCore")
                if core_mod is None:
                    try:
                        import PyQt6.QtWebEngineCore as core_mod
                    except Exception:
                        core_mod = None
                if core_mod is not None:
                    QWebEnginePage = getattr(core_mod, "QWebEnginePage", None)
            if QWebEnginePage is None:
                raise RuntimeError("无法导入 QWebEnginePage")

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

    import webview  # GUI 后端走 pywebview 默认选择（Qt 优先，其次 GTK）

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
    api._window = window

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

    _patch_qt_mouse_selection()  # 恢复左键拖选文字（见函数注释）；无 Qt 后端时内部直接返回
    _set_app_identity(None)  # 窗口身份（app_id / WM_CLASS）与 .desktop 对齐，任务栏图标可区分
    # 在主线程（即未来的 GUI 线程）预创建 DevTools 控制器，使桥接线程的
    # toggle_devtools 只需发信号即可排队到 GUI 线程执行（见 SeekieApi.toggle_devtools）；
    # 无 Qt 后端时 ensure 内部返回 None，无副作用。GUI 后端本身交给 pywebview
    # 默认选择（Qt(PyQt6/PySide6) 优先、其次 GTK），不再自行探测。
    api.ensure_qt_devtools_controller()
    print("seekie-rewrite 使用 pywebview 默认 GUI 后端（Qt 优先，其次 GTK）", flush=True)
    icon = _icon_path()  # doc/logo.png（包内 assets/logo.png），用作窗口/任务栏图标
    attempts = [
        {"debug": args.debug, "icon": icon},
        {"debug": args.debug},  # 个别 pywebview 版本 start() 无 icon 参数时回退（见下方 TypeError 处理）
    ]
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
