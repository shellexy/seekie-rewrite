import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

_spec = importlib.util.spec_from_file_location(
    "seekie_app", Path(__file__).resolve().parent.parent / "app.py"
)
seekie_app = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(seekie_app)


class FakeBaseView:
    press_calls = 0
    move_calls = 0

    def mousePressEvent(self, event):
        FakeBaseView.press_calls += 1
        event.base_press = True

    def mouseMoveEvent(self, event):
        FakeBaseView.move_calls += 1
        event.base_move = True


class FakeWebView(FakeBaseView):
    """模拟 pywebview 的重写：只记 drag_pos，不调用父类。"""

    def mousePressEvent(self, event):
        event.pywebview_press = True

    def mouseMoveEvent(self, event):
        event.pywebview_move = True


class FakeBrowserView:
    WebView = FakeWebView


class FakeEvent:
    def __init__(self):
        self.global_pos = (10, 20)

    def button(self):
        return 1

    def buttons(self):
        return 1

    def globalPos(self):
        return self.global_pos


class QtMousePatchTest(unittest.TestCase):
    def setUp(self):
        FakeBaseView.press_calls = 0
        FakeBaseView.move_calls = 0
        # 恢复未打补丁的类方法（模块级类在测试间共享）
        self._orig_press = FakeWebView.__dict__["mousePressEvent"]
        self._orig_move = FakeWebView.__dict__["mouseMoveEvent"]
        if hasattr(FakeWebView, "_seekie_mouse_patched"):
            delattr(FakeWebView, "_seekie_mouse_patched")

    def tearDown(self):
        FakeWebView.mousePressEvent = self._orig_press
        FakeWebView.mouseMoveEvent = self._orig_move
        if hasattr(FakeWebView, "_seekie_mouse_patched"):
            delattr(FakeWebView, "_seekie_mouse_patched")

    def test_patch_forwards_press_and_move_to_base(self):
        stub = types.ModuleType("webview.platforms.qt")
        stub.BrowserView = FakeBrowserView
        with mock.patch.dict(sys.modules, {"webview.platforms.qt": stub}):
            ok = seekie_app._patch_qt_mouse_selection()
        self.assertTrue(ok)
        self.assertTrue(getattr(FakeWebView, "_seekie_mouse_patched"))

        view = FakeWebView.__new__(FakeWebView)
        ev = FakeEvent()
        view.mousePressEvent(ev)  # 无 parent 的假件也不应报错，且应转发父类
        self.assertEqual(FakeBaseView.press_calls, 1)
        self.assertTrue(getattr(ev, "base_press", False))

        ev2 = FakeEvent()
        view.mouseMoveEvent(ev2)
        self.assertEqual(FakeBaseView.move_calls, 1)
        self.assertTrue(getattr(ev2, "base_move", False))

        # 幂等：第二次调用不重复包装
        with mock.patch.dict(sys.modules, {"webview.platforms.qt": stub}):
            self.assertTrue(seekie_app._patch_qt_mouse_selection())


if __name__ == "__main__":
    unittest.main()
