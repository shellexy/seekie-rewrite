import tomllib
import unittest
from pathlib import Path

from seekie_rewrite import app as seekie_app
from seekie_rewrite.server import FRONTEND_DIR

ROOT = Path(__file__).resolve().parent.parent


class PackagingTest(unittest.TestCase):
    def test_pyproject_entry_point_and_data_files(self):
        with open(ROOT / "pyproject.toml", "rb") as f:
            cfg = tomllib.load(f)
        self.assertEqual(cfg["project"]["name"], "seekie-rewrite")
        self.assertEqual(
            cfg["project"]["scripts"]["seekie-rewrite"], "seekie_rewrite.app:main"
        )
        data_files = cfg["tool"]["setuptools"]["data-files"]
        self.assertIn("share/applications", data_files)
        self.assertTrue(
            any(k.startswith("share/icons/") for k in data_files), data_files
        )
        pkg_data = cfg["tool"]["setuptools"]["package-data"]["seekie_rewrite"]
        self.assertIn("assets/logo.png", pkg_data)
        self.assertIn("frontend/vendor/*.js", pkg_data)

    def test_desktop_file_contents(self):
        text = (ROOT / "packaging" / "seekie-rewrite.desktop").read_text(encoding="utf-8")
        self.assertIn("[Desktop Entry]", text)
        self.assertIn("Exec=seekie-rewrite", text)
        self.assertIn("Icon=seekie-rewrite", text)
        self.assertIn("Name=seekie-rewrite", text)
        # StartupWMClass 必须与程序侧 APP_ID一致（KDE 任务栏据此匹配图标/分组）
        self.assertIn(f"StartupWMClass={seekie_app.APP_ID}", text)

    def test_logo_copies_identical_and_icon_path(self):
        doc_logo = (ROOT / "doc" / "logo.png").read_bytes()
        self.assertEqual(doc_logo, (ROOT / "seekie_rewrite" / "assets" / "logo.png").read_bytes())
        self.assertEqual(doc_logo, (ROOT / "packaging" / "seekie-rewrite.png").read_bytes())
        icon = seekie_app._icon_path()
        self.assertIsNotNone(icon)
        self.assertTrue(Path(icon).is_file())
        self.assertEqual(Path(icon).name, "logo.png")

    def test_cards_default_collapsed_and_stream_autoscroll(self):
        js = (FRONTEND_DIR / "app.js").read_text(encoding="utf-8")
        # 卡片（完成态与流式态）默认带 collapsed 类，按钮初始文案为「展开」
        self.assertIn('"turn-card collapsed"', js)
        self.assertIn('"turn-card streaming collapsed"', js)
        # 收起时流式追加后统一滚动区跟随输出光标（而非无条件滚到底）
        self.assertIn("ensureCursorVisible", js)
        # 按会话记住主滚动位置：切走前保存、切回时恢复
        self.assertIn("sessionScroll.set(currentSessionId, els.cardFlow.scrollTop)", js)
        self.assertIn("sessionScroll.get(id)", js)
        self.assertIn("flow.scrollTop = target", js)
        # 从未访问过的会话（无保存位置）启动/切换时落到最后一卡
        self.assertIn("sessionScroll.has(id)", js)
        # 进/出单栏对比仅在模型信息栏不可见时才自动滚动
        self.assertIn("function isCardMetaVisible", js)
        self.assertIn("if (!isCardMetaVisible(card)) scrollCardMetaToTop(card)", js)
        # 进入/退出对比、目录跳转时以模型信息栏对齐主界面顶部（而非卡片边框顶部）
        self.assertIn("function scrollCardMetaToTop", js)
        self.assertIn('card.querySelector(".turn-meta")', js)
        self.assertNotIn('card.scrollIntoView({ behavior: "smooth", block: "start" })', js)
        self.assertNotIn('diffWrap.scrollIntoView({ behavior: "smooth", block: "start" })', js)
        self.assertNotIn('target.scrollIntoView({ behavior: "smooth", block: "start" })', js)
        # 最后一卡贴顶：临时补足底部内边距让目标位置可达，手动滚动/切会话时收起
        self.assertIn("metaAlignPadApplied", js)
        self.assertIn("metaAlignSpacer", js)
        self.assertIn("clearMetaAlignPad", js)
        # 收起卡最大高度占满主界面可视高度（100cqh），不再固定 320px
        css = (FRONTEND_DIR / "style.css").read_text(encoding="utf-8")
        self.assertIn("100cqh", css)
        self.assertIn(".turn-card.collapsed {", css)
        self.assertNotIn("max-height: 320px", css)
        # 分栏高亮常驻两栏：按 chunk-group 切片渲染；生成结束自动算（按轮次缓存）
        self.assertIn("function fillGroupsFromDiff", js)
        # spans 是码点偏移、JS 下标是 UTF-16：分组范围须换算（emoji 会让边界提前）
        self.assertIn("codePointToUtf16Map", js)
        self.assertIn("function makeUnifiedPane", js)
        self.assertIn("subgrid", css)
        self.assertIn(".chunk-group", css)
        self.assertIn(".merged-head", css)
        self.assertNotIn("chunk-sep", css)
        self.assertIn("computeDiffCached", js)
        self.assertIn("diff-mini-stats", js)
        self.assertNotIn("（绿色）", js)
        self.assertNotIn("（红色）", js)

    def test_frontend_head_toc_and_counts(self):
        html = (FRONTEND_DIR / "index.html").read_text(encoding="utf-8")
        js = (FRONTEND_DIR / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("main-head", html)  # 页内标题行已移除，标题进窗口标题栏
        self.assertIn('id="tocBtn"', html)  # 右上角悬浮目录按钮
        self.assertIn('id="tocPanel"', html)
        self.assertIn('id="tocExportBtn"', html)  # 目录顶栏右侧导出链接
        self.assertIn("buildSessionHtml", js)  # HTML 导出生成（每卡双列表格）
        self.assertIn('id="streamStatus"', html)  # 流式状态移到输入区
        self.assertIn("set_window_title", js)  # 标题同步桥接调用
        self.assertIn("pane-count", js)  # 卡片标题右侧字数
        self.assertIn("chunk-group", js)  # 切块分组（组间 border-top 虚线仅视觉）
        self.assertNotIn("chunk-sep", js)
        # 导出走 Blob 下载：启动时开启 pywebview 下载处理（弹原生保存框）
        self.assertIn("ALLOW_DOWNLOADS", (ROOT / "seekie_rewrite" / "app.py").read_text(encoding="utf-8"))

    def test_frontend_inside_package(self):
        self.assertTrue((FRONTEND_DIR / "index.html").is_file())
        self.assertTrue((FRONTEND_DIR / "app.js").is_file())
        self.assertTrue((FRONTEND_DIR / "vendor" / "diff-match-patch.js").is_file())


class AppIdentityTest(unittest.TestCase):
    """窗口身份（Wayland app_id / X11 WM_CLASS）必须与 .desktop 的 seekie-rewrite 对齐，
    否则 KDE 任务栏会把多个 pywebview 程序合并成同一个图标。"""

    def _install_fakes(self):
        import sys
        import types

        saved = {}

        def swap(name, mod):
            saved[name] = sys.modules.get(name)
            sys.modules[name] = mod

        qt_calls = []

        class FakeQGuiApplication:
            @staticmethod
            def setApplicationName(v):
                qt_calls.append(("setApplicationName", v))

            @staticmethod
            def setApplicationDisplayName(v):
                qt_calls.append(("setApplicationDisplayName", v))

            @staticmethod
            def setDesktopFileName(v):
                qt_calls.append(("setDesktopFileName", v))

        qtgui = types.ModuleType("PyQt6.QtGui")
        qtgui.QGuiApplication = FakeQGuiApplication
        pkg = types.ModuleType("PyQt6")
        pkg.QtGui = qtgui
        swap("PyQt6", pkg)
        swap("PyQt6.QtGui", qtgui)

        glib_calls = []

        class FakeGLib:
            @staticmethod
            def set_prgname(v):
                glib_calls.append(("set_prgname", v))

            @staticmethod
            def set_application_name(v):
                glib_calls.append(("set_application_name", v))

        gi = types.ModuleType("gi")
        gi.require_version = lambda *_a, **_k: None
        repo = types.ModuleType("gi.repository")
        repo.GLib = FakeGLib
        gi.repository = repo
        swap("gi", gi)
        swap("gi.repository", repo)
        return saved, qt_calls, glib_calls

    def _restore(self, saved):
        import sys

        for name, mod in saved.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod

    def test_qt_identity_sets_app_id_and_desktop_filename(self):
        saved, qt_calls, glib_calls = self._install_fakes()
        try:
            seekie_app._set_app_identity("qt")
        finally:
            self._restore(saved)
        self.assertIn(("setApplicationName", "seekie-rewrite"), qt_calls)
        self.assertIn(("setDesktopFileName", "seekie-rewrite"), qt_calls)
        self.assertEqual(glib_calls, [])  # qt 后端不应触碰 GLib

    def test_gtk_identity_sets_prgname(self):
        saved, qt_calls, glib_calls = self._install_fakes()
        try:
            seekie_app._set_app_identity("gtk")
        finally:
            self._restore(saved)
        self.assertIn(("set_prgname", "seekie-rewrite"), glib_calls)
        self.assertIn(("set_application_name", "seekie-rewrite"), glib_calls)
        self.assertEqual(qt_calls, [])  # gtk 后端不应触碰 Qt


if __name__ == "__main__":
    unittest.main()
