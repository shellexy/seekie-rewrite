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
SeekieApi = seekie_app.SeekieApi


class FakeClipboard:
    def __init__(self):
        self._text = ""

    def setText(self, t):
        self._text = t

    def text(self):  # noqa: A003 - 模拟 Qt API
        return self._text


class FakeQApplication:
    _instance = None

    @classmethod
    def instance(cls):
        return cls._instance


def _install_fake_qt(clipboard):
    app = types.SimpleNamespace(clipboard=lambda: clipboard)
    FakeQApplication._instance = app
    widgets = types.ModuleType("PyQt6.QtWidgets")
    widgets.QApplication = FakeQApplication
    return {"PyQt6.QtWidgets": widgets}


class QtClipboardTest(unittest.TestCase):
    def setUp(self):
        self.clip = FakeClipboard()
        self.stub = _install_fake_qt(self.clip)

    def tearDown(self):
        FakeQApplication._instance = None

    def test_write_then_read_roundtrip(self):
        with mock.patch.dict(sys.modules, self.stub):
            api = SeekieApi()
            r = api.clipboard_write("你好，剪贴板")
            self.assertEqual(r, {"ok": True})
            self.assertEqual(self.clip.text(), "你好，剪贴板")
            r2 = api.clipboard_read()
            self.assertEqual(r2, {"ok": True, "text": "你好，剪贴板"})


class SubprocessFallbackTest(unittest.TestCase):
    def test_write_via_xclip_when_qt_and_gtk_unavailable(self):
        api = SeekieApi()
        api._clipboard_write_qt = lambda text: False
        api._clipboard_write_gtk = lambda text: False
        seen = {}

        def fake_run(cmd, **kw):
            seen["cmd"] = cmd
            seen["input"] = kw.get("input")
            return types.SimpleNamespace(returncode=0, stdout="")

        with mock.patch.object(seekie_app.shutil, "which", return_value="/usr/bin/xclip"), \
             mock.patch.object(seekie_app.subprocess, "run", fake_run):
            self.assertTrue(api._clipboard_write("abc"))
        self.assertEqual(seen["cmd"][0], "xclip")
        self.assertEqual(seen["input"], "abc")

    def test_read_via_xclip(self):
        api = SeekieApi()
        api._clipboard_read_qt = lambda: None
        api._clipboard_read_gtk = lambda: None

        def fake_run(cmd, **kw):
            return types.SimpleNamespace(returncode=0, stdout="从剪贴板读回")

        with mock.patch.object(seekie_app.shutil, "which", return_value="/usr/bin/xclip"), \
             mock.patch.object(seekie_app.subprocess, "run", fake_run):
            self.assertEqual(api._clipboard_read(), "从剪贴板读回")


if __name__ == "__main__":
    unittest.main()
