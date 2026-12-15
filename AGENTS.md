# AGENTS.md — seekie-rewrite

给在本仓库工作的 AI agent 的工作说明。项目产品/功能细节见 `README.md`，本文只写
**必须遵守的约定、命令和踩过的坑**，不要在这里复制一遍 README。

## 项目一句话

桌面长文本/Markdown 流式重写工具：Python + `pywebview`（GUI 走 pywebview 默认选择：
PyQt6→PySide6→GTK），本地 Python HTTP+SSE 后端转发 OpenAI 兼容接口，原生
HTML/CSS/JS 前端（无构建），JSONL + SQLite 存储。用户主要在 Linux 桌面手动测试
（Qt 与 `PYWEBVIEW_GUI=gtk python3 app.py` 两种后端都会试）。

## 常用命令

```bash
python3 -m unittest discover -s tests -v   # 全量测试（47 个左右，改动后必须跑）
python3 -m unittest tests.test_packaging   # 只跑打包/资源一致性测试
python3 app.py                             # 开发模式启动桌面窗口
python3 app.py --server-only --port 18765 --config-dir .tmp-cfg   # 无头调试前端
pip install . --break-system-packages      # 安装到 ~/.local/bin/seekie-rewrite
```

## 目录速览

* `seekie_rewrite/app.py` — 桌面入口、`SeekieApi` 桥接（剪贴板、DevTools、窗口标题）、Qt 鼠标选择补丁
* `seekie_rewrite/server.py` — HTTP+SSE 服务、API、重写编排、block spans 计算
* `seekie_rewrite/chunking.py` — token 估算、Markdown 保护、切块
* `seekie_rewrite/llm.py` — OpenAI 兼容流式客户端（仅标准库）
* `seekie_rewrite/store.py` — `config.json` / SQLite / `log.jsonl`
* `seekie_rewrite/frontend/` — `index.html`、`style.css`（全主题变量在 `:root`）、`app.js`、`diff-worker.js`、`vendor/diff-match-patch.js`
* `packaging/`、`doc/logo.png`、`seekie_rewrite/assets/logo.png` — logo 三份副本必须字节一致（有测试断言），换 logo 时同步替换三处
* `tests/` — `test_chunking.py`、`test_server.py`、`test_devtools_api.py`、`test_clipboard_api.py`、`test_qt_mouse_patch.py`、`test_packaging.py`

## 不可违反的约束（改代码前先读这节）

### 存储与日志

* `log.jsonl` 每行**严格五字段** `{model, temp, top_p, input, output}`，`input` 第一行是预设提示词；完整一轮才写，中断/未完成不写。
* SQLite 只软删除（`deleted` 标记），**永远不要物理删除行或改写 `log.jsonl`**。
* 新列入已有表时写 `CREATE` + `PRAGMA table_info` 迁移（参考 `turns.block_spans` 的做法），保证旧库可升级。

### 切块（`chunking.py`）

* 不变式：所有块拼接逐字等于原文（含换行）；透传块位置不变。
* 先按行打包，目标 \~512 token，允许范围 200–550；整行是原子单位，单行超 550 时先整行挪到下一个切块（前一块不截取该行片段），在新块内仍超限才句→子句→字符硬切兜底，不要"切到 512"硬补满、不要为凑满前块把一行切成两半跨块发送。
* 待重写区域或尾块 <60 token：尾块借行补足，整段 <60 时透传不调 LLM。
* token 公式不要改：`汉字*0.6 + 非汉字*0.3`（内部用十分位整数）；用户改数值时同步改测试与 README。

### LLM 请求

* 发送内容严格为 `预设提示词 + "\n" + 待重写块`，透传所选 `temperature`/`top_p`。
* 预设是**全局共享列表**（一份 `config.presets`），不要改成按服务/提供商存放。
* 终端调试打印（每块的模型/温度/预设/input/流式 output）是**用户有意要求保留**的行为，不要"清理"掉。
* SSE 支持多任务并发：不要全局加锁串行化；停止走"停止接口 + 中断本地连接"双路，且不落日志。

### 桌面/GUI 桥接（最容易踩坑的部分）

* **绝不在同一进程导入第二种 Qt 绑定**（PyQt6 与 PySide6 共存会崩溃）。判断当前绑定只能看 `sys.modules` 里已加载的（参考 `_loaded_qt_module`），不要主动 `import` 去探测。
* 剪贴板只能走原生桥接 `SeekieApi.clipboard_write/read`；前端**禁用 `navigator.clipboard`**（pywebview Qt 后端权限回调有 bug）。
* JS-API 回调线程不是 GUI 线程：创建/操作窗口控件、开 DevTools、设窗口标题都必须**编组回主线程**（Qt 用主线程创建的控制器 QObject 信号；GTK 用 `GLib.idle_add`）。已有工具函数：`_call_on_gtk_main_thread`、`_schedule_on_gtk_main`、`ensure_qt_devtools_controller`，新功能优先复用。
* 下载/导出走前端 Blob + `webview.settings["ALLOW_DOWNLOADS"] = True`（在 `main()` 里 `import webview` 后设置）；不要重新引入 `create_file_dialog` 桥接方案（用户已明确弃用）。
* GUI 后端选择交给 pywebview 默认值，不要加 `SEEKIE_GUI` 之类的自定义选择逻辑（已删除，用户不要）。
* 窗口身份：`APP_ID="seekie-rewrite"`，Qt `setDesktopFileName`、GTK `GLib.set_prgname`，必须与 `packaging/seekie-rewrite.desktop` 的 `StartupWMClass` 一致（有测试断言）。

### 前端

* 无构建、原生 JS；新功能不要引入框架/包管理器。
* Diff 在 Web Worker 里算（`diff_cleanupSemantic()` 直接调用、就地修改 mutation 返回 `undefined`，不要把它当返回值用）；流式期间不算，生成结束/历史卡片挂载后自动算并把分栏高亮（`fillGroupsFromDiff` 按 chunk-group 切片）常驻渲染进统一栏的原文/结果两列（列优先 DOM、subgrid 按组对齐）、按轮次缓存不重算；「对比差异」按钮只切换单栏混合对比，增删统计紧跟在按钮行「删除」右边（文案不带"（绿色）/（红色）"字样）。
* 主题色全部在 `style.css` 的 `:root` 变量里。改主题时同步这些硬编码处：`.new-btn:hover`、`.pane` 边框、`.primary-btn` 渐变与阴影、`.provider-pane` 背景、`.add-provider` 边框、`.field:focus` 阴影、滚动条 thumb、`app.js` 导出 HTML 模板色、`app.py` 的 `background_color`。改完用 `grep` 确认无旧色残留。
* 卡片默认收起：高度随内容自适应、最高占满主界面（`.card-flow`，`container-type: size` + `.turn-card.collapsed` 的 `max-height: 100cqh`）可视高度，原文/结果合并为一个 `.pane-scroll` 统一滚动区在卡内滚动（内部链 `flex:1 + min-height:0`，改动时注意别让内容撑破；合并表头 `.merged-head` 在滚动区内 sticky），两列按 chunk-group（现有分隔线边界切分、透传块并入其后组）以 subgrid 对齐行高，不支持时降级为两列自然堆叠、窄屏回退上下堆叠；「展开」后不限高、由卡片流整体滚动；自动滚动到卡片用 `scrollCardMetaToTop` 以模型信息栏（`.turn-meta`）对齐主界面顶部，不要直接对卡片 `scrollIntoView(block:"start")`：目录跳转无条件滚动，进/出单栏对比因在原卡片位置内替换显示，用 `isCardMetaVisible` 判断——信息栏已可见就不滚动、不可见（展开态）才滚；切会话恢复各自滚动位置（`sessionScroll.has` 区分从未访问），无保存位置时（启动首个会话/首次打开）直接落到最后一卡而非顶部；最后一卡靠在 `.card-flow` 流尾临时放空白 spacer（`metaAlignSpacer`/`metaAlignPadApplied`，手动滚动/切会话时收起；不要改 flow 的 padding-bottom，会缩小内容盒使 100cqh 缩短）才可达，切会话恢复滚动位置时同样补足；流式收起时统一滚动区用 `ensureCursorVisible` 跟随输出光标（不要无条件滚到底，否则右栏新输出会被左栏长文本推到可视区上方）；组间虚线边框只做视觉（`.chunk-group` 的 `border-top`，复制/Diff/日志都不含，分隔元素已不存在）。
* 标题规则：会话标题有效（非空且不等于「新会话」）才显示 `<标题> - seekie-rewrite`，设置页显示 `模型设置 - seekie-rewrite`。

## 工作方式（用户偏好）

* **用中文回复**。用户经常连续微调 UI（主题、间距、文案），改动要小步、改完即验证。
* commit 信息风格为 `dsh: ...`
* UI 改动必须截图验证再交付；截图/临时文件用完清理，不要把临时配置目录、mock 脚本、浏览器 profile 留在工作区。
* 涉及下载、剪贴板、DevTools 等桌面专属行为时，headless 浏览器测不出来要明说，让用户在桌面端验证。

## 验证方法（本环境可用的配方）

* 全量测试：`python3 -m unittest discover -s tests -v`，改动后跑一遍并如实报告结果。
* 前端截图：起 `--server-only` 后用 headless Chrome（`--headless=new --no-sandbox --disable-dev-shm-usage --remote-debugging-port=...`）经 CDP 截图；需要数据时先往临时 `--config-dir` 里 seed 会话/卡片，或用 mock 上游（127.0.0.1 小型 HTTP 服务回 SSE 分片）走真实重写链路。
* 结束时杀掉后台服务进程并删除临时目录（`.tmp-cfg`、`.chrome-*`、`__pycache__`）。
* 注意：headless Chrome 在本环境无法真实落盘下载（Blob 下载测不通是环境限制，不是应用 bug），可以验证到"已触发下载逻辑"为止并向用户说明。
