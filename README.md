# seekie-rewrite

[![Version](https://img.shields.io/github/v/release/shellexy/seekie-rewrite?label=version\&style=flat-square)](https://github.com/shellexy/seekie-rewrite/releases) [![Build](https://github.com/shellexy/seekie-rewrite/actions/workflows/build.yml/badge.svg)](https://github.com/shellexy/seekie-rewrite/actions/workflows/build.yml) [![License: MIT](https://img.shields.io/badge/license-MIT-green?style=flat-square)](LICENSE) ![Platform](https://img.shields.io/badge/platform-Linux%20%7C%20Windows%20%7C%20macOS-lightgrey?style=flat-square)

桌面端文本润色与智能重写工具：面向长文本（3 万字以上）与多段落 Markdown 文档的流式重写客户端，支持 OpenAI 兼容协议、智能切块重写、红绿差异对比以及规范化的 JSONL 语料日志保存。

## 截图

![MainWindow with diff inline](./screenshots/diff-inline.png "主窗口，显示了对比差异界面")

<nav role="doc-toc" aria-label="目录">
<div role="heading" aria-level="2">目录</div>
<ul>
  <li><a href="#user-content-seekie-rewrite">seekie-rewrite</a>
    <ul>
      <li><a href="#user-content-截图">截图</a></li>
      <li><a href="#user-content-技术栈">技术栈</a></li>
      <li><a href="#user-content-安装与运行">安装与运行</a></li>
      <li><a href="#user-content-核心规则">核心规则</a>
        <ul>
          <li><a href="#user-content-token-估算">Token 估算</a></li>
          <li><a href="#user-content-markdown-不重写元素透传">Markdown 不重写元素（透传）</a></li>
          <li><a href="#user-content-切块规则">切块规则</a></li>
          <li><a href="#user-content-差异对比diff-mode">差异对比（Diff Mode）</a></li>
          <li><a href="#user-content-数据存储">数据存储</a></li>
        </ul>
      </li>
      <li><a href="#user-content-界面">界面</a></li>
      <li><a href="#user-content-测试">测试</a></li>
      <li><a href="#user-content-目录">目录</a></li>
      <li><a href="#user-content-许可证">许可证</a></li>
    </ul>
  </li>
</ul>
</nav>

## 技术栈

* **桌面容器**：Python + `pywebview`（GUI 后端走 pywebview 默认选择：Qt（PyQt6/PySide6-WebEngine）优先，其次 GTK）
* **后端服务**：Python 标准库本地 HTTP + SSE 服务（同源供前端调用，避免 CORS；负责 OpenAI 协议转发、切块调度与本地文件读写），仅依赖标准库
* **前端界面**：HTML + CSS + 原生 JS（无构建单文件逻辑，柔和浅紫白卡片风）
* **数据存储**：JSONL 语料日志 + SQLite（会话/UI 元数据）

## 安装与运行

```bash
# 在项目根目录安装（用户级，命令落到 ~/.local/bin/seekie-rewrite）
pip install . --break-system-packages

seekie-rewrite            # 打开桌面窗口（应用菜单中亦有图标入口）
seekie-rewrite --server-only --port 8765   # 仅启动服务（无头/调试）
```

* pip 会自动安装依赖 `pywebview`、`PyQt6`、`PyQt6-WebEngine`；若系统已通过 apt 装好（`python3-pywebview python3-pyqt6 python3-pyqt6.qtwebengine`），pip 会直接复用
* 安装同时生成：桌面菜单文件 `~/.local/share/applications/seekie-rewrite.desktop` 与图标 `~/.local/share/icons/hicolor/512x512/apps/seekie-rewrite.png`（`doc/logo.png`），在 GNOME/KDE 等菜单中可搜索「seekie-rewrite」启动；窗口图标同样使用此 logo
* KDE/GNOME 任务栏图标区分：窗口身份（Wayland app_id / X11 WM_CLASS）由程序在启动时设为 `seekie-rewrite`（`seekie_rewrite/app.py` 的 `_set_app_identity`，Qt 用 `setDesktopFileName/setApplicationName`、GTK 用 `set_prgname`），与 `.desktop` 文件名及 `StartupWMClass=seekie-rewrite` 对齐；不设置时 pywebview 窗口会退化为相同的默认身份（如 `python3`），任务栏就会把多个 pywebview 程序合并为同一图标
* 卸载：`pip uninstall seekie-rewrite --break-system-packages`
* 开发模式也可直接运行（不走安装）：`python3 app.py` 或 `python3 -m seekie_rewrite`

窗口大小、当前模型/服务、预设列表等持久化到 `~/.config/seekie-rewrite/config.json`。可用 `--config-dir` 或环境变量 `SEEKIE_REWRITE_HOME` 覆盖配置目录（测试/多实例）。

## 核心规则

### Token 估算

```
estimated_tokens = 汉字数 * 0.6 + 非汉字数 * 0.3
```

汉字指 CJK 统一表意文字等（`[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff …]`）。

### Markdown 不重写元素（透传）

以下元素不调用 LLM，按原样、原位置保留到最终输出（含换行）：

* ATX 标题（`#`、`##`…）与 Setext 标题（文本行 + `===`/`---` 下划线）
* 块级公式 `$$ ... $$`（支持多行）；行内公式 `$...$` 拆为透传片段，避免被切块或 LLM 破坏
* 图片 `![alt](url)`（独立行透传，正文内嵌图同样拆为透传片段）
* Markdown 表格块（表头 + `|---|` 分隔行 + 数据行）
* 附带：围栏代码块 ` ``` ` 与主题分隔线也透传

### 切块规则

* **先按行切**：逐行打包到 200–550 token 允许范围内并尽量接近 512（加入下一行更接近 512 且不超过 550 才加入）；不再硬切补满，避免破坏语义。单行本身超过 550 token 时先整行挪到下一个切块（前一块不截取该行片段，避免让 LLM 收到跨块残句），在新块内仍超限才按句/子句拆分，实在无标点才按字符切
* 区域尾块太短（<60 token）时，从前一块按行挪一行/几行补到 ≥60 token；待重写文本总量 <60 token 时整段原样返回、不调用 LLM
* 标题/公式/图片/表格等透传元素会打断文本区域，其前一段的尾块会偏小，这是保护这些元素不被改写的必要代价
* 所有块拼接与原文逐字相等，换行完整保留
* 发送内容严格为 `预设提示词 + "\n" + 待重写块`，透传 `temperature` / `top_p`，使用所选模型所属服务在模型设置中的 `api_base` / `api_key`
* 后端按块顺序经 SSE 流式推送，前端以 100ms 节流合批追加文本节点；流式中不计算 Diff
* **并发重写**：每张卡片是独立任务，输入框发送后立即清空可继续输入并发送到新卡片，无需等待上一轮完成；切换会话不影响进行中的任务（切回后流式卡片恢复显示）
* 点击流式卡片上的「停止生成」通过停止接口 + 中断本地连接双路终止该任务的上游流与后续块；未完成轮次不写入日志（主按钮始终为「重写」，用于开始新卡片）
* 桌面端复制/粘贴走 Python 原生剪贴板桥接（Qt/GTK/xclip 等），避开 pywebview Qt 后端权限回调给 `setFeaturePermission` 传 int 的 bug（`navigator.clipboard` 在该后端不可靠）
* **终端调试输出**：每次 LLM 请求在启动终端打印模型、温度、Top_p、预设、完整 input 与流式 output（完成/中断均有结束标记）
* **文本拖选**：pywebview 的 Qt `WebView.mousePressEvent/mouseMoveEvent` 实现吞掉了鼠标按下/移动事件（不调用父类），导致卡片文字无法左键拖选；应用启动时打补丁将其转发给 `QWebEngineView`

### 差异对比（Diff Mode）

* 不含「显示修改说明」开关
* 生成结束后在 **Web Worker** 中用 `diff-match-patch` + `diff_cleanupSemantic()` 异步计算（流式期间不算；按轮次缓存，切会话回来不重算），左右分栏高亮直接显示在统一栏的「原文 / 重写结果」两列里，两列按切块分组（每组对应一个重写块边界区间）以 CSS Grid subgrid 对齐行高，组间虚线边框分隔（仅视觉）
* 按钮行紧跟「删除」右边显示增删统计：`新增 X 字 · 删减 Y 字`（绿色为新增、红色为删减）
* 点击「对比差异」切换到单栏混合对比，再点「退出对比」回到分栏；删减红色下划线删除线高亮、新增绿色高亮下划线

### 数据存储

`~/.config/seekie-rewrite/log.jsonl` —— 整轮全部块完成时，将整轮输入与最终输出作为一行追加（`ensure_ascii=False`，单次 write + `fsync`）。每行严格五字段：

```json
{"model": "...", "temp": 0.7, "top_p": 0.9, "input": "预设提示词\n完整原文", "output": "完整输出（含透传块）"}
```

`~/.config/seekie-rewrite/state.sqlite3` —— `sessions(id, title, preset_name, created_at, updated_at)` 与
`turns(id, session_id, log_offset, log_length, prompt, raw_input, output, model, temp, top_p, elapsed_ms, created_at, deleted)`。
删除会话/卡片仅更新 SQLite 软删除标记，不破坏 `log.jsonl` 历史语料。

## 界面

* 左侧栏：`+ 新建重写`、会话历史列表（标题/摘要预览/更新时间/重命名·删除菜单）、底部「模型设置」
* 右侧：会话标题显示在窗口标题栏（「标题 - seekie-rewrite」，无有效标题时仅显示 seekie-rewrite）、卡片流（原文/重写结果合并为一个栏：合并表头在同一滚动区内吸顶显示两栏名与字数、只有一个「展开」按钮，两列按切块分组对齐滚动（组间虚线边框仅视觉），**默认收起**：卡片高度随内容自适应、最高占满主界面可视高度，在统一滚动区内滚动，点击「展开」后高度随内容自适应（不设上限，由卡片流整体滚动）；收起时流式输出会让滚动区跟随输出光标保持新文字可见；自动滚动到卡片时以卡片的模型信息栏对齐主界面顶部：目录跳转无条件滚动，进/出对比因在原卡片位置内显示、信息栏已可见时不滚动；切换会话会记住各自滚动位置，无保存位置的会话（启动/首次打开）直接落到最后一卡；右上角悬浮目录图标按钮打开本会话导航弹窗，每条显示两行原文、点击跳转到对应卡片，顶栏右侧「导出」可把本会话导出为 HTML（每卡仅原文/重写结果双列表格））、卡片操作（复制原文/复制结果/重新生成/对比差异·退出对比/继续润色/删除）
* 卡片原文/重写结果栏与底部输入框均支持右键菜单（输入框：剪切/复制/粘贴/全选/清空；卡片栏：复制整栏/复制选中部分/全选该栏，菜单覆盖整栏含文字下方空白区，选中片段也支持右键复制）
* 输入区：多行输入（**高度随内容自适应**，上限 38vh 后内部滚动，`Ctrl+Enter` 发送，发送后立即清空可继续下一条）、模型下拉（按服务分组汇总）、温度（默认 1.0）、Top_p（0.1–1.5，含 0.85/0.95）、预设选择/编辑、重写按钮（进行中任务在各自卡片上停止）
* 模型设置页：左侧服务列表（末尾固定「添加服务」，可选中/删除）、右侧编辑名称、`api_base`、密码遮罩 `api_key`、多行模型列表（每行一个），修改后自动持久化；预设提示词是**所有服务共享的全局列表**（不是每个服务一份）
* 快捷键：桌面窗口中按 `Ctrl+Shift+I`（或 F12）打开/关闭开发者工具

## 测试

```bash
python3 -m unittest discover -s tests -v
```

覆盖：切块不变式（拼接 == 原文、按行打包 200–550 且尽量接近 512、尾块借行 ≥60、<60 token 不重写、跨段落空行合并、30k 混合 Markdown 透传）、Token 公式、HTTP/SSE 全流程（含 Mock 上游核验请求格式与日志五字段）、停止中断不落盘、软删除不改日志。

## 目录

```
app.py                     # 开发模式入口（转发到 seekie_rewrite.app:main）
pyproject.toml             # pip 安装配置（命令 seekie-rewrite + .desktop/图标 data-files）
seekie_rewrite/
  app.py                   # 桌面入口（pywebview + 本地服务、剪贴板/DevTools 桥接）
  chunking.py              # Token估算、Markdown保护、切块
  llm.py                   # OpenAI兼容流式客户端（标准库）
  server.py                # HTTP + SSE 服务、API、重写编排
  store.py                 # config.json / SQLite / log.jsonl
  frontend/
    index.html  style.css  app.js
    diff-worker.js         # Diff Web Worker
    vendor/diff-match-patch.js
  assets/logo.png          # 窗口图标（与 doc/logo.png 相同）
packaging/
  seekie-rewrite.desktop   # 桌面菜单文件
  seekie-rewrite.png       # 桌面图标（与 doc/logo.png 相同）
tests/
```

## 许可证

MIT，见 [LICENSE](LICENSE)。注：`seekie_rewrite/frontend/vendor/diff-match-patch.js` 为 Google 的 diff-match-patch 库（Apache-2.0），其自身许可证不变。
