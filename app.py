#!/usr/bin/env python3
"""seekie-rewrite 桌面入口（开发模式 shim）。

正式安装后使用 `seekie-rewrite` 命令（见 pyproject.toml 的 console_scripts，
入口为 seekie_rewrite.app:main）；在仓库内可继续用 `python3 app.py`。
"""

from seekie_rewrite.app import main

if __name__ == "__main__":
    main()
