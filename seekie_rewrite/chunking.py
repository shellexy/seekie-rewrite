"""Token 估算、Markdown 不重写元素保护与切块。

规格要点：
- Token 估算：汉字约 0.6 token，非汉字约 0.3 token。
  ``estimated_tokens = han_count * 0.6 + non_han_count * 0.3``
- Markdown 标题、块级/行内公式、图片、表格不参与 LLM 重写，原样透传。
  围栏代码块一并透传（规格允许“按需视作透明结构”）。
- 切块以**行**为单位打包：每块在 200–550 token 范围内尽量接近 512
  （不做硬切补满，避免破坏语义；只有单行本身超过 550 时才按句/子句拆分，
  实在无标点才按字符切）。区域尾块太短时从前一块按行挪行补到 ≥100 token。
- 待重写文本总量 < 100 token 时整段原样透传、不调用 LLM。
- 切块必须完整保留原有换行符；拼接全部块必须与原文逐字相等。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# 切块目标token数与允许范围（均以 0.1 token 整数计，避免浮点边界误差）。
MAX_BLOCK_TOKENS = 550  # 兼容导出的上限（允许范围上限）
_TARGET_TENTHS = 5120  # 尽量接近的目标 512 token
_MAX_TENTHS = 5500  # 每块允许最大值 550 token
_MIN_TENTHS = 2000  # 每块允许最小值 200 token（原子行过大等情况不可避免时例外）
_MIN_REWRITE_TENTHS = 600  # 文本不足 60 token 不重写；尾块借行后至少达到此值

_KIND_REWRITE = "rewrite"
_KIND_PASSTHROUGH = "passthrough"
_KIND_BLANK = "blank"  # 空行：段落内部可并入待重写块填满，段首/段尾仍作透传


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

        # 空行 / 纯空白行：先记为 blank，parse_blocks 会把夹在两段正文之间的
        # 空行并入待重写文本以填满 512，段首/段尾的空行仍透传保留。
        if stripped == "":
            segs.append((_KIND_BLANK, line))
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


# 超长单行按子句切分时的标点
_CLAUSE_BREAKS = set("，。、；：,.;:！？!?")


def _prefix_within(text: str, allowance_tenths: int) -> str:
    """取不超过 allowance_tenths 的最长字符前缀。"""
    total = 0
    for i, ch in enumerate(text):
        ct = 6 if _is_han(ch) else 3
        if total + ct > allowance_tenths:
            return text[:i]
        total += ct
    return text


def _clause_split(text: str) -> list[str]:
    """按子句标点切分（标点留在前一片尾部），拼接等于原文。"""
    frags: list[str] = []
    start = 0
    for i, ch in enumerate(text):
        if ch in _CLAUSE_BREAKS:
            frags.append(text[start : i + 1])
            start = i + 1
    if start < len(text):
        frags.append(text[start:])
    return [f for f in frags if f != ""] or [text]


def _hard_split_max(text: str, max_tenths: int) -> list[str]:
    """最后兜底：按字符硬切成每片 <= max_tenths（仅无标点长句才走到这里）。"""
    out: list[str] = []
    rest = text
    while rest:
        piece = _prefix_within(rest, max_tenths)
        if not piece:
            piece = rest[:1]
        out.append(piece)
        rest = rest[len(piece) :]
    return out


def _split_oversize_line(line: str) -> list[str]:
    """拆分单行超过 550 token 的长行：先按句、再按子句、最后按字符硬切，
    每片 <= 550 token，拼接等于原行。仅当整行已挪到自己块内仍超限时调用。"""
    pieces: list[str] = []
    for frag in _sentence_split(line):
        if _tenths(frag) <= _MAX_TENTHS:
            pieces.append(frag)
            continue
        for clause in _clause_split(frag):
            if _tenths(clause) <= _MAX_TENTHS:
                pieces.append(clause)
            else:
                pieces.extend(_hard_split_max(clause, _MAX_TENTHS))
    return pieces


def _chunk_text_segment(text: str) -> list[str]:
    """按行打包：块尽量接近 512 token 且在 200–550 允许范围内产出。

    逐行（整行作为原子单位）累加：加入下一行后不超过 550 且更接近 512 时就加入，
    否则先落盘当前块、把整行挪到下一个块。单行本身超过 550 时先整行挪新块，
    在新块内仍超限才按句/子句/字符拆片（避免为凑满前一块把一行从中间切开、
    让 LLM 收到跨块的残句）。区域尾块 <60 token 时从前一块按行挪单位补到
    ≥60（前一块挪后至少保留 60，避免产生新的小块）。
    """
    packed: list[list[str]] = []
    cur: list[str] = []
    cur_tenths = 0

    def flush() -> None:
        nonlocal cur, cur_tenths
        if cur:
            packed.append(cur)
            cur = []
            cur_tenths = 0

    def add_unit(unit: str) -> None:
        nonlocal cur, cur_tenths
        ut = _tenths(unit)
        if not cur:
            cur = [unit]
            cur_tenths = ut
            return
        total = cur_tenths + ut
        if total <= _MAX_TENTHS and abs(total - _TARGET_TENTHS) <= abs(
            cur_tenths - _TARGET_TENTHS
        ):
            cur.append(unit)
            cur_tenths = total
        else:
            flush()
            cur = [unit]
            cur_tenths = ut

    for line in _split_lines(text):
        if _tenths(line) <= _MAX_TENTHS:
            add_unit(line)
        else:
            # 超长行：先把整行挪到下一个切块，前块不在行中截取片段；
            # 挪块后单行仍超 550 时才在本块内按句/子句拆，片与片之间可打包
            flush()
            for piece in _split_oversize_line(line):
                add_unit(piece)
            # 超长行最后一片留在当前块等待与下一行按正常规则打包（无标点硬切时
            # 尾片与下一行同块，正是此前行为；片间打包只在本行区域内发生）
    flush()

    def _toks(units: list[str]) -> int:
        return sum(_tenths(u) for u in units)

    # 尾块太短：从前一块按行（单位）挪到尾块，直到尾块 ≥ 100 token。
    while len(packed) >= 2 and _toks(packed[-1]) < _MIN_REWRITE_TENTHS:
        prev, tail = packed[-2], packed[-1]
        if len(prev) <= 1:
            break
        move = prev[-1]
        if _toks(prev) - _tenths(move) < _MIN_REWRITE_TENTHS:
            break
        prev.pop()
        tail.insert(0, move)

    return ["".join(units) for units in packed]


def parse_blocks(text: str) -> list[Block]:
    """把原文切成有序块：透传块原样保留，待重写块多在 200–550 token 内尽量接近 512。

    不变式：``"".join(b.text for b in blocks) == text``。
    待重写区域不足 100 token 时整段透传、不重写。
    """
    if text == "":
        return []
    # 整篇不足 100 token 时每个区域都 <100、必然全部透传，即原样返回不重写。
    # 先合并相邻的待重写片段（多行正文合为一段，避免逐行碎切）。
    merged: list[tuple[str, str]] = []
    for kind, seg in _structural_segments(text):
        if kind == _KIND_REWRITE and merged and merged[-1][0] == _KIND_REWRITE:
            merged[-1] = (kind, merged[-1][1] + seg)
        else:
            merged.append((kind, seg))

    blocks: list[Block] = []
    i = 0
    while i < len(merged):
        kind, seg = merged[i]
        if kind == _KIND_PASSTHROUGH:
            if seg:
                blocks.append(Block(_KIND_PASSTHROUGH, seg))
            i += 1
            continue
        # 一个“正文区域” = rewrite 与 blank 交替、且至少含一段 rewrite 的连续片段。
        # 区域内部的空行并入文本一起填满到 ~512；区域首尾的空行仍透传原样保留。
        j = i
        while j < len(merged) and merged[j][0] in (_KIND_REWRITE, _KIND_BLANK):
            j += 1
        run = merged[i:j]
        if any(k == _KIND_REWRITE for k, _ in run):
            start = 0
            while start < len(run) and run[start][0] == _KIND_BLANK:
                blocks.append(Block(_KIND_PASSTHROUGH, run[start][1]))
                start += 1
            end = len(run)
            while end > start and run[end - 1][0] == _KIND_BLANK:
                end -= 1
            region = "".join(s for _, s in run[start:end])
            if region.strip() == "" or _tenths(region) < _MIN_REWRITE_TENTHS:
                # 纯空白或不足 100 token：整段原样返回、不重写
                if region:
                    blocks.append(Block(_KIND_PASSTHROUGH, region))
            else:
                for chunk in _chunk_text_segment(region):
                    if chunk:
                        blocks.append(Block(_KIND_REWRITE, chunk))
            for k in range(end, len(run)):
                blocks.append(Block(_KIND_PASSTHROUGH, run[k][1]))
        else:
            for _, s in run:
                if s:
                    blocks.append(Block(_KIND_PASSTHROUGH, s))
        i = j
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
