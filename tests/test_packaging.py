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

    def test_logo_copies_identical_and_icon_path(self):
        doc_logo = (ROOT / "doc" / "logo.png").read_bytes()
        self.assertEqual(doc_logo, (ROOT / "seekie_rewrite" / "assets" / "logo.png").read_bytes())
        self.assertEqual(doc_logo, (ROOT / "packaging" / "seekie-rewrite.png").read_bytes())
        icon = seekie_app._icon_path()
        self.assertIsNotNone(icon)
        self.assertTrue(Path(icon).is_file())
        self.assertEqual(Path(icon).name, "logo.png")

    def test_frontend_inside_package(self):
        self.assertTrue((FRONTEND_DIR / "index.html").is_file())
        self.assertTrue((FRONTEND_DIR / "app.js").is_file())
        self.assertTrue((FRONTEND_DIR / "vendor" / "diff-match-patch.js").is_file())


if __name__ == "__main__":
    unittest.main()
