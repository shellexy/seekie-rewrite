"""Token 估算、Markdown 不重写元素保护与切块。

规格要点：
- Token 估算：汉字约 0.6 token，非汉字约 0.3 token。
  ``estimated_tokens = han_count * 0.6 + non_han_count * 0.3``
- Markdown 标题、块级/行内公式、图片、表格不参与 LLM 重写，原样透传。
  围栏代码块一并透传（规格允许“按需视作透明结构”）。
- 每块送往 LLM 的待重写文本估算 token 必须严格 ``< 512``。
- 切块必须完整保留原有换行符；拼接全部块必须与原文逐字相等。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# 每块 token 上限（严格小于 512）。以十分之一 token 的整数避免浮点边界误差。
MAX_BLOCK_TOKENS = 512
_LIMIT_TENTHS = MAX_BLOCK_TOKENS * 10  # 5120

_KIND_REWRITE = "rewrite"
_KIND_PASSTHROUGH = "passthrough"


def _is_han(ch: str) -> bool:
    o = ord(ch)
    return (
        0x3400 <= o <= 0x4DBF  # CJK 扩展 A
        or 0x4E00 <= o <= 0x9FFF  # CJK 统一表意文字
        or 0xF900 <= o <= 0xFAFF  # CJK 兼容表意文字
        or 0x20000 <= o <= 0x2A6DF
        or 0x2A700 <= o <= 0x2EBEF
        or 0x30000 <= o <= 0x323AF
    )


def _tenths(text: str) -> int:
    """以 0.1 token 为单位返回估算值（整数，便于严格比较）。"""
    han = 0
    for ch in text:
        if _is_han(ch):
            han += 1
    non_han = len(text) - han
    return han * 6 + non_han * 3


def estimated_tokens(text: str) -> float:
    """按规格公式估算 token 数：汉字 0.6，非汉字 0.3。"""
    return _tenths(text) / 10.0


@dataclass(frozen=True)
class Block:
    kind: str  # "rewrite" | "passthrough"
    text: str

    @property
    def estimated_tokens(self) -> float:
        return estimated_tokens(self.text)

    @property
    def is_rewrite(self) -> bool:
        return self.kind == _KIND_REWRITE


def _split_lines(text: str) -> list[str]:
    """按 ``\\n`` 切行并保留行尾换行（``\\r\\n`` 的 ``\\r`` 留在行内）。"""
    lines: list[str] = []
    start = 0
    for i, ch in enumerate(text):
        if ch == "\n":
            lines.append(text[start : i + 1])
            start = i + 1
    if start < len(text):
        lines.append(text[start:])
    return lines


def _body(line: str) -> str:
    return line.rstrip("\r\n")


_ATX_RE = re.compile(
    r"^[ \t]{0,3}#{1,6}(?:[ \t]+.*|[ \t]*[\u3400-\u9fff\uf900-\ufaff].*)?$"
)
_SETEXT_RE = re.compile(r"^[ \t]{0,3}(?:=+|-+)[ \t]*$")
_THEMATIC_RE = re.compile(r"^[ \t]{0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$")
_TABLE_SEP_CELL_RE = re.compile(r"^:?-{1,}:?$")
_IMAGE_LINE_RE = re.compile(
    r"^!\[[^\]]*\](?:\([^()\s]+(?:\s+\"[^\"]*\")?\)|\([^()\s]+\))$"
)
_FENCE_RE = re.compile(r"^([`~])\1{2,}")


def _is_table_separator2(body: str) -> bool:
    """标准表格分隔行，如 ``|---|---|``、``| :--- | ---: |``（要求含 | 或与表头同列数）。"""
    s = body.strip()
    if "-" not in s or "|" not in s:
        return False
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    cells = [c.strip() for c in s.split("|")]
    return len(cells) >= 1 and all(_TABLE_SEP_CELL_RE.match(c) for c in cells)


# 行内保护片段：行内图片、行内代码、行内公式。逐个匹配，公式再做二次校验。
_INLINE_RE = re.compile(
    r"(?P<img>!\[[^\]]*\]\((?:[^()\s]|\([^()\s]*\))+(?:\s+\"[^\"]*\")?\))"
    r"|(?P<code2>``[^`][\s\S]*?``)"
    r"|(?P<code>`[^`\n]+`)"
    r"|(?P<math>(?<!\\)\$(?!\$)(?:\\.|[^\\\n$])*?(?<!\\)\$(?!\$))"
)


def _valid_inline_math(span: str) -> bool:
    if len(span) < 3:  # $$ 已由块级处理排除；至少 $x$
        return False
    inner = span[1:-1]
    if not inner or inner[0].isspace() or inner[-1].isspace():
        return False
    if "\n" in inner or "$" in inner:
        return False
    # 两侧被字母/数字紧贴的多半不是公式边界（如价格$5与$10之间），
    # 但内容本身的校验已覆盖常见情况；这里仅拒绝纯空白见上。
    return True


def _split_inline(line: str) -> list[tuple[str, str]]:
    """把一行切成 (kind, text) 片段；行内公式/图片/代码为透传片段。"""
    out: list[tuple[str, str]] = []
    pos = 0

    def push(kind: str, text: str) -> None:
        if not text:
            return
        if kind == _KIND_REWRITE and text.strip() == "":
            kind = _KIND_PASSTHROUGH
        out.append((kind, text))

    for m in _INLINE_RE.finditer(line):
        if m.lastgroup == "math" and not _valid_inline_math(m.group()):
            continue  # 不切分，该 $…$ 内容留在普通文本中
        if m.start() > pos:
            push(_KIND_REWRITE, line[pos : m.start()])
        push(_KIND_PASSTHROUGH, m.group())
        pos = m.end()
    if pos < len(line):
        push(_KIND_REWRITE, line[pos:])
    if not out:
        push(_KIND_REWRITE, line)
    return out


def _structural_segments(text: str) -> list[tuple[str, str]]:
    """按行扫描：结构块（标题/公式/图片/表格/代码块/空行）透传，正文行再拆行内保护。"""
    lines = _split_lines(text)
    segs: list[tuple[str, str]] = []
    n = len(lines)
    i = 0
    while i < n:
        line = lines[i]
        body = _body(line)
        stripped = body.strip()

        # 空行 / 纯空白行：透传连接符
        if stripped == "":
            segs.append((_KIND_PASSTHROUGH, line))
            i += 1
            continue

        # 围栏代码块 ``` / ~~~
        fence_m = _FENCE_RE.match(stripped)
        if fence_m:
            ch = fence_m.group(1)
            run = len(fence_m.group(0))
            j = i + 1
            while j < n:
                s2 = _body(lines[j]).strip()
                if s2.startswith(ch * run):
                    j += 1
                    break
                j += 1
            segs.append((_KIND_PASSTHROUGH, "".join(lines[i:j])))
            i = j
            continue

        # 块级公式 $$ ... $$（可单行自闭合）
        if stripped.startswith("$$"):
            if len(stripped) > 2 and stripped.find("$$", 2) != -1:
                segs.append((_KIND_PASSTHROUGH, line))
                i += 1
                continue
            j = i + 1
            while j < n:
                if "$$" in lines[j]:
                    j += 1
                    break
                j += 1
            segs.append((_KIND_PASSTHROUGH, "".join(lines[i:j])))
            i = j
            continue

        # ATX 标题
        if _ATX_RE.match(body):
            segs.append((_KIND_PASSTHROUGH, line))
            i += 1
            continue

        # 独立图片行
        if _IMAGE_LINE_RE.match(stripped):
            segs.append((_KIND_PASSTHROUGH, line))
            i += 1
            continue

        # 表格块：当前行含 | 且下一行是分隔行；后续含 | 的行一并透传
        if "|" in body and i + 1 < n and _is_table_separator2(_body(lines[i + 1])):
            j = i + 2
            while j < n and lines[j].strip() != "" and "|" in lines[j]:
                j += 1
            segs.append((_KIND_PASSTHROUGH, "".join(lines[i:j])))
            i = j
            continue

        # Setext 标题：文本行 + === / --- 下划线
        if i + 1 < n and _SETEXT_RE.match(_body(lines[i + 1])):
            segs.append((_KIND_PASSTHROUGH, line + lines[i + 1]))
            i += 2
            continue

        # 主题分隔线 --- / *** / ___
        if _THEMATIC_RE.match(body):
            segs.append((_KIND_PASSTHROUGH, line))
            i += 1
            continue

        # 普通正文行（含行内保护拆分）
        segs.extend(_split_inline(line))
        i += 1
    return segs


_SENTENCE_END = set("。！？.!?")
_CLOSERS = set("\"”’')）】」』")


def _sentence_split(text: str) -> list[str]:
    """按句末标点切分，标点后的闭合引号/括号留在同一片段；小数点不误切。"""
    frags: list[str] = []
    start = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in _SENTENCE_END:
            if ch == ".":
                nxt = text[i + 1] if i + 1 < n else ""
                if nxt.isdigit() and i > start and text[i - 1].isdigit():
                    i += 1
                    continue  # 小数点内的 . 不切
            j = i + 1
            while j < n and text[j] in _CLOSERS:
                j += 1
            frags.append(text[start:j])
            start = j
            i = j
            continue
        i += 1
    if start < n:
        frags.append(text[start:])
    elif start == 0:
        frags.append(text)
    return [f for f in frags if f != ""] or [text]


def _hard_split(text: str) -> list[str]:
    """单句过长时按字符硬切，每片 < 512 token，换行原样保留在片内。"""
    out: list[str] = []
    buf: list[str] = []
    buf_tenths = 0
    for ch in text:
        ct = 6 if _is_han(ch) else 3
        if buf and buf_tenths + ct >= _LIMIT_TENTHS:
            out.append("".join(buf))
            buf = []
            buf_tenths = 0
        buf.append(ch)
        buf_tenths += ct
    if buf:
        out.append("".join(buf))
    return out


def _chunk_text_segment(text: str) -> list[str]:
    """把一段待重写文本切成每块 < 512 token：优先按行累加合并，超长单行再按句/字符切。"""
    blocks: list[str] = []
    cur: list[str] = []
    cur_tenths = 0

    def flush() -> None:
        nonlocal cur_tenths
        if cur:
            blocks.append("".join(cur))
            cur.clear()
            cur_tenths = 0

    def add_piece(piece: str) -> None:
        nonlocal cur_tenths
        if not piece:
            return
        pt = _tenths(piece)
        if pt < _LIMIT_TENTHS:
            if cur and cur_tenths + pt >= _LIMIT_TENTHS:
                flush()
            cur.append(piece)
            cur_tenths += pt
            return
        # 单片过长：先落盘当前缓冲，再按句切；单句仍过长则硬切成独立块
        flush()
        frags = _sentence_split(piece)
        if len(frags) == 1:
            for hard in _hard_split(piece):
                blocks.append(hard)
            return
        for frag in frags:
            if _tenths(frag) < _LIMIT_TENTHS:
                add_piece(frag)
            else:
                flush()
                for hard in _hard_split(frag):
                    blocks.append(hard)

    for line in _split_lines(text):
        add_piece(line)
    flush()
    return blocks


def parse_blocks(text: str) -> list[Block]:
    """把原文切成有序块：透传块原样保留，待重写块逐块 < 512 token。

    不变式：``"".join(b.text for b in blocks) == text``。
    """
    if text == "":
        return []
    # 仅合并相邻的待重写片段（正文多行合为一段再切块，避免逐行碎切）；
    # 透传块保持结构扫描的粒度（标题、空行、公式块各自成块，便于调试核查）。
    merged: list[tuple[str, str]] = []
    for kind, seg in _structural_segments(text):
        if kind == _KIND_REWRITE and merged and merged[-1][0] == _KIND_REWRITE:
            merged[-1] = (kind, merged[-1][1] + seg)
        else:
            merged.append((kind, seg))

    blocks: list[Block] = []
    for kind, seg in merged:
        if not seg:
            continue
        if kind == _KIND_PASSTHROUGH:
            blocks.append(Block(_KIND_PASSTHROUGH, seg))
        else:
            if seg.strip() == "":
                blocks.append(Block(_KIND_PASSTHROUGH, seg))
            else:
                for chunk in _chunk_text_segment(seg):
                    if chunk:
                        blocks.append(Block(_KIND_REWRITE, chunk))
    return blocks


def compose_prompt(preset_prompt: str, block: str) -> str:
    """发送给 LLM 的内容：``预设提示词 + "\\n" + 待重写块``（预设为空时仅块本身）。"""
    if preset_prompt:
        return preset_prompt + "\n" + block
    return block


__all__ = [
    "Block",
    "MAX_BLOCK_TOKENS",
    "compose_prompt",
    "estimated_tokens",
    "parse_blocks",
]
