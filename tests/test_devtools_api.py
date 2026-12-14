import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from seekie_rewrite import app as seekie_app

SeekieApi = seekie_app.SeekieApi


class FakeInspector:
    def __init__(self):
        self.shown = 0
        self.closed = 0

    def show(self):
        self.shown += 1

    def close(self):
        self.closed += 1


class FakeSettings:
    def __init__(self):
        self.extras = None

    def set_enable_developer_extras(self, v):
        self.extras = v


class FakeGtkWebView:
    def __init__(self):
        self.inspector = FakeInspector()
        self.settings = FakeSettings()

    def get_inspector(self):
        return self.inspector

    def get_settings(self):
        return self.settings


class FakeScrolled:
    def __init__(self, child):
        self._child = child

    def get_child(self):
        return self._child


class FakeGtkWindow:
    def __init__(self, child):
        self._child = child

    def get_children(self):
        return [self._child]


class GtkDevToolsTest(unittest.TestCase):
    def test_toggle_nested_gtk_webview(self):
        wv = FakeGtkWebView()
        api = SeekieApi()
        api._window = types.SimpleNamespace(native=FakeGtkWindow(FakeScrolled(wv)))

        r1 = api.toggle_devtools()
        self.assertEqual(r1, {"ok": True, "backend": "gtk"})
        self.assertEqual(wv.inspector.shown, 1)
        self.assertTrue(wv.settings.extras)

        r2 = api.toggle_devtools()
        self.assertTrue(r2["ok"])
        self.assertEqual(wv.inspector.closed, 1)


class FakeQtDevPage:
    instances = []

    def __init__(self, *args):
        self.args = args
        FakeQtDevPage.instances.append(self)


class FakeQtDevView:
    instances = []

    def __init__(self):
        self._visible = False
        self.page_obj = None
        FakeQtDevView.instances.append(self)

    def setPage(self, page):
        self.page_obj = page

    def resize(self, w, h):
        self.size = (w, h)

    def setWindowTitle(self, t):
        self.title = t

    def isVisible(self):
        return self._visible

    def show(self):
        self._visible = True

    def hide(self):
        self._visible = False

    def raise_(self):
        pass


class FakeQtMainPage:
    def __init__(self):
        self.devtools_page = None

    def profile(self):
        return "fake-profile"

    def setDevToolsPage(self, page):
        self.devtools_page = page


class FakeQtMainView:
    def __init__(self):
        self._page = FakeQtMainPage()

    def page(self):
        return self._page

    def children(self):
        return []


class FakeQtBrowserView:
    """pywebview qt 的 native 是 QMainWindow，其 .webview 是 QWebEngineView。"""

    def __init__(self):
        self.webview = FakeQtMainView()


class QtDevToolsTest(unittest.TestCase):
    def test_toggle_qt_creates_one_devtools_view(self):
        FakeQtDevPage.instances.clear()
        FakeQtDevView.instances.clear()
        widgets = types.ModuleType("PyQt6.QtWebEngineWidgets")
        widgets.QWebEngineView = FakeQtDevView
        core = types.ModuleType("PyQt6.QtWebEngineCore")
        core.QWebEnginePage = FakeQtDevPage
        stubs = {
            "PyQt6.QtWebEngineWidgets": widgets,
            "PyQt6.QtWebEngineCore": core,
        }
        with mock.patch.dict(sys.modules, stubs):
            api = SeekieApi()
            browser = FakeQtBrowserView()
            api._window = types.SimpleNamespace(native=browser)

            r1 = api.toggle_devtools()
            self.assertEqual(r1, {"ok": True, "backend": "qt"})
            self.assertEqual(len(FakeQtDevView.instances), 1)
            dev_view = FakeQtDevView.instances[0]
            self.assertTrue(dev_view.isVisible())
            self.assertIsInstance(dev_view.page_obj, FakeQtDevPage)
            self.assertIs(browser.webview.page().devtools_page, dev_view.page_obj)

            r2 = api.toggle_devtools()
            self.assertTrue(r2["ok"])
            self.assertFalse(dev_view.isVisible())
            self.assertEqual(len(FakeQtDevView.instances), 1)  # 复用同一窗口


class QtDevToolsQueuedTest(unittest.TestCase):
    """Qt 后端运行时 toggle 必须经 GUI 线程控制器信号排队，不得在桥接线程同步创建
    （同步创建会报跨线程父子错误并让 Chromium 崩溃）。"""

    def test_toggle_emits_controller_signal_without_sync_creation(self):
        api = SeekieApi()
        api._window = types.SimpleNamespace(native=FakeQtBrowserView())
        emitted = []

        class FakeSignal:
            def emit(self):
                emitted.append(1)

        api._qt_controller = types.SimpleNamespace(toggle_requested=FakeSignal())
        with mock.patch.object(SeekieApi, "_running_qt_app", return_value=object()):
            r = api.toggle_devtools()
        self.assertEqual(r, {"ok": True, "backend": "qt"})
        self.assertEqual(emitted, [1])
        self.assertIsNone(api._qt_dev_view)  # 未同步创建，等待 GUI 线程执行


class GtkDevToolsThreadingTest(unittest.TestCase):
    """GTK 桥接回调在工作线程：切换须经 idle_add 排队到主线程，
    不得在工作线程直接操作 inspector（会死锁并 abort）。"""

    def test_toggle_from_worker_thread_queues_to_main(self):
        idle_callbacks = []

        class FakeGLib:
            @staticmethod
            def idle_add(fn):
                idle_callbacks.append(fn)
                return 1

        gi = types.ModuleType("gi")
        gi.require_version = lambda *_a, **_k: None
        repo = types.ModuleType("gi.repository")
        repo.GLib = FakeGLib
        gi.repository = repo
        stubs = {"gi": gi, "gi.repository": repo}

        wv = FakeGtkWebView()
        api = SeekieApi()
        api._window = types.SimpleNamespace(native=FakeGtkWindow(FakeScrolled(wv)))

        result = []
        with mock.patch.dict(sys.modules, stubs):
            t = threading.Thread(target=lambda: result.append(api.toggle_devtools()))
            t.start()
            t.join(timeout=5)
        self.assertFalse(t.is_alive())
        self.assertEqual(result, [{"ok": True, "backend": "gtk"}])
        self.assertEqual(wv.inspector.shown, 0)  # 工作线程未直接操作
        self.assertEqual(len(idle_callbacks), 1)
        self.assertFalse(idle_callbacks[0]())  # 模拟主循环执行一次后不再重复
        self.assertEqual(wv.inspector.shown, 1)


class WindowTitleTest(unittest.TestCase):
    """set_window_title：Qt 经控制器信号排队、GTK 工作线程经 idle 排队，实际设置在 GUI/主线程。"""

    def test_qt_path_emits_title_signal(self):
        api = SeekieApi()
        api._window = types.SimpleNamespace(title="old")
        emitted = []

        class FakeSignal:
            def emit(self, t):
                emitted.append(t)

        api._qt_controller = types.SimpleNamespace(title_requested=FakeSignal())
        with mock.patch.object(SeekieApi, "_running_qt_app", return_value=object()):
            r = api.set_window_title("我的会话 - seekie-rewrite")
        self.assertEqual(r, {"ok": True})
        self.assertEqual(emitted, ["我的会话 - seekie-rewrite"])
        self.assertEqual(api._window.title, "old")  # 未在桥接线程直设
        api._apply_window_title(emitted[0])
        self.assertEqual(api._window.title, "我的会话 - seekie-rewrite")

    def test_gtk_worker_thread_schedules(self):
        idle_callbacks = []

        class FakeGLib:
            @staticmethod
            def idle_add(fn):
                idle_callbacks.append(fn)
                return 1

        gi = types.ModuleType("gi")
        gi.require_version = lambda *_a, **_k: None
        repo = types.ModuleType("gi.repository")
        repo.GLib = FakeGLib
        gi.repository = repo
        stubs = {"gi": gi, "gi.repository": repo}

        api = SeekieApi()
        api._window = types.SimpleNamespace(title="old")
        result = []
        with mock.patch.dict(sys.modules, stubs):
            t = threading.Thread(target=lambda: result.append(api.set_window_title("T - seekie-rewrite")))
            t.start()
            t.join(timeout=5)
        self.assertFalse(t.is_alive())
        self.assertEqual(result, [{"ok": True}])
        self.assertEqual(api._window.title, "old")
        self.assertEqual(len(idle_callbacks), 1)
        idle_callbacks[0]()
        self.assertEqual(api._window.title, "T - seekie-rewrite")


class FakeSaveWindow:
    def __init__(self, result):
        self._result = result
        self.calls = []

    def create_file_dialog(self, dialog_type, save_filename=""):
        self.calls.append((dialog_type, save_filename))
        return self._result


class SaveExportTest(unittest.TestCase):
    """save_export_html：弹原生保存对话框并写文件；Qt 经信号、GTK 经 idle 排队到 GUI/主线程。"""

    def test_direct_save_writes_file(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "会话.html"
            api = SeekieApi()
            api._window = FakeSaveWindow((str(path),))
            with mock.patch.object(SeekieApi, "_running_qt_app", return_value=None):
                r = api.save_export_html("<html>hi</html>", "会话.html")
            self.assertTrue(r["ok"])
            self.assertEqual(r["path"], str(path))
            self.assertEqual(path.read_text(encoding="utf-8"), "<html>hi</html>")
            self.assertEqual(api._window.calls[0][1], "会话.html")
            self.assertEqual(int(api._window.calls[0][0]), 30)  # FileDialog.SAVE

    def test_cancelled_dialog(self):
        api = SeekieApi()
        api._window = FakeSaveWindow(None)
        with mock.patch.object(SeekieApi, "_running_qt_app", return_value=None):
            r = api.save_export_html("<html/>", "x.html")
        self.assertEqual(r, {"ok": False, "cancelled": True})

    def test_qt_path_emits_save_signal(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "q.html"
            api = SeekieApi()
            api._window = FakeSaveWindow((str(path),))
            emitted = []

            class FakeSignal:
                def emit(self):
                    emitted.append(1)
                    api._do_pending_save()  # 模拟 GUI 线程槽执行

            api._qt_controller = types.SimpleNamespace(save_requested=FakeSignal())
            with mock.patch.object(SeekieApi, "_running_qt_app", return_value=object()):
                r = api.save_export_html("<p>q</p>", "q.html")
            self.assertEqual(emitted, [1])
            self.assertTrue(r["ok"])
            self.assertEqual(path.read_text(encoding="utf-8"), "<p>q</p>")

    def test_gtk_worker_thread_schedules(self):
        idle_callbacks = []

        class FakeGLib:
            @staticmethod
            def idle_add(fn):
                idle_callbacks.append(fn)
                return 1

        gi = types.ModuleType("gi")
        gi.require_version = lambda *_a, **_k: None
        repo = types.ModuleType("gi.repository")
        repo.GLib = FakeGLib
        gi.repository = repo
        stubs = {"gi": gi, "gi.repository": repo}

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "g.html"
            api = SeekieApi()
            api._window = FakeSaveWindow((str(path),))
            result = []
            with mock.patch.dict(sys.modules, stubs):
                t = threading.Thread(target=lambda: result.append(api.save_export_html("<p>g</p>", "g.html")))
                t.start()
                t.join(timeout=0.5)
                self.assertTrue(t.is_alive())  # 等主线程弹框期间阻塞在桥接线程
                self.assertEqual(len(idle_callbacks), 1)
                idle_callbacks[0]()  # 模拟主循环执行（弹框+写文件）
                t.join(timeout=5)
            self.assertFalse(t.is_alive())
            self.assertTrue(result[0]["ok"])
            self.assertEqual(path.read_text(encoding="utf-8"), "<p>g</p>")


class NoWindowTest(unittest.TestCase):
    def test_no_window_returns_error_not_raise(self):
        api = SeekieApi()
        r = api.toggle_devtools()
        self.assertFalse(r["ok"])
        self.assertIn("尚未创建", r["error"])


if __name__ == "__main__":
    unittest.main()
