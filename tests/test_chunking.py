import unittest

from seekie_rewrite.chunking import estimated_tokens, parse_blocks


def passthrough_texts(text):
    return [b.text for b in parse_blocks(text) if not b.is_rewrite]


class TokenEstimateTest(unittest.TestCase):
    def test_formula(self):
        self.assertAlmostEqual(estimated_tokens("你好"), 1.2)
        self.assertAlmostEqual(estimated_tokens("abc"), 0.9)
        self.assertAlmostEqual(estimated_tokens("你好abc"), 2.1)
        self.assertAlmostEqual(estimated_tokens("，。\n"), 0.9)
        self.assertAlmostEqual(estimated_tokens(""), 0.0)


class ParseBlocksTest(unittest.TestCase):
    def assert_invariants(self, text):
        blocks = parse_blocks(text)
        self.assertEqual("".join(b.text for b in blocks), text)
        for b in blocks:
            if b.is_rewrite:
                self.assertLessEqual(b.estimated_tokens, 550, b.text[:80])
                self.assertNotEqual(b.text.strip(), "")
        return blocks

    def test_headings_formula_image_table_passthrough(self):
        text = (
            "# 标题一\n\n"
            "第一段正文，讲述背景。\n"
            "## 小节二\n\n"
            "$$\nE = mc^2\n$$\n\n"
            "| 名 | 值 |\n| --- | --- |\n| 甲 | 1 |\n\n"
            "![示意图](http://example.com/a.png)\n\n"
            "最后一段正文。\n"
        )
        blocks = self.assert_invariants(text)
        passes = [b.text for b in blocks if not b.is_rewrite]
        self.assertIn("# 标题一\n", passes)
        self.assertIn("## 小节二\n", passes)
        self.assertIn("$$\nE = mc^2\n$$\n", passes)
        self.assertIn("| 名 | 值 |\n| --- | --- |\n| 甲 | 1 |\n", passes)
        self.assertIn("![示意图](http://example.com/a.png)\n", passes)

    def test_setext_heading(self):
        text = "小节标题\n===\n正文第一句。\n"
        self.assert_invariants(text)
        self.assertIn("小节标题\n===\n", passthrough_texts(text))

    def test_table_without_leading_pipe(self):
        text = "名 | 值\n--- | ---\n甲 | 1\n正文。\n"
        self.assert_invariants(text)
        self.assertIn("名 | 值\n--- | ---\n甲 | 1\n", passthrough_texts(text))

    def test_inline_formula_and_image(self):
        text = "公式 $E=mc^2$ 很重要，图片 ![a](http://x/y.png) 在此。\n第二行。\n"
        self.assert_invariants(text)
        passes = passthrough_texts(text)
        self.assertTrue(any("$E=mc^2$" in p for p in passes), passes)
        self.assertTrue(any("![a](http://x/y.png)" in p for p in passes), passes)

    def test_crlf_preserved(self):
        text = "第一行\r\n第二行\r\n第三行\r\n"
        blocks = self.assert_invariants(text)
        self.assertIn("\r\n", "".join(b.text for b in blocks))

    def test_blank_lines_preserved_between_paragraphs(self):
        text = "段落一。\n\n\n段落二。\n\n段落三。\n"
        self.assert_invariants(text)

    def test_code_fence_passthrough(self):
        text = "前文。\n\n```python\nprint('hi')\n```\n\n后文。\n"
        self.assert_invariants(text)
        self.assertTrue(any("```python" in p for p in passthrough_texts(text)))

    def test_oversize_single_line_no_punctuation_hard_split(self):
        text = "字" * 3000 + "\n下一行。\n"
        blocks = self.assert_invariants(text)
        rewrites = [b for b in blocks if b.is_rewrite]
        self.assertGreater(len(rewrites), 3)
        for b in rewrites[:-1]:
            self.assertGreaterEqual(b.estimated_tokens, 500)

    def test_oversize_line_moves_to_next_block_before_splitting(self):
        # 超长行先整行挪到下一个切块：前一块只含前文整行、不含该行任何片段；
        # 在新块内拆出的片只与本行各片打包（每块 <=550 且以完整句号结尾的片在自己块内）
        first_line = "前文内容。" * 60 + "\n"
        sentence = "这是一个完整的句子，用于测试超长行的块边界处理是否正确无误。"
        long_line = sentence * 50 + "\n"
        blocks = self.assert_invariants(first_line + long_line)
        rewrites = [b for b in blocks if b.is_rewrite]
        self.assertGreaterEqual(len(rewrites), 3)
        self.assertEqual(rewrites[0].text, first_line)
        rest = "".join(b.text for b in rewrites[1:])
        self.assertEqual(rest, long_line)

    def test_blocks_fill_close_to_512(self):
        # 尽量切成接近 512 token 的块：长文本区域里除尾块外每块都应接近上限
        sentence = "这是一个用于测试切块边界的完整句子，内容长度适中。"
        text = (sentence * 120) + "\n"
        blocks = self.assert_invariants(text)
        rewrites = [b for b in blocks if b.is_rewrite]
        self.assertGreater(len(rewrites), 2)
        for b in rewrites[:-1]:
            self.assertGreaterEqual(b.estimated_tokens, 490, b.text[:40])

    def test_paragraphs_merge_across_blank_lines_to_fill(self):
        # 空行不再把段落切成小块：按行打包到 200–550 且尽量接近 512
        para = "这是用于填充测试的段落内容，包含若干句子。" * 17
        text = "\n\n".join([para, para, para]) + "\n"
        blocks = self.assert_invariants(text)
        rewrites = [b for b in blocks if b.is_rewrite]
        self.assertGreaterEqual(len(rewrites), 2)
        self.assertGreaterEqual(rewrites[0].estimated_tokens, 400)
        self.assertIn("\n\n", rewrites[0].text)  # 段间空行保留在块内

    def test_tail_block_borrows_line_from_previous(self):
        l1 = "字" * 500 + "\n"  # ~300 token
        l2 = "文" * 334 + "\n"  # ~200 token
        l3 = "语" * 50 + "\n"  # ~30 token（打包后尾块不足 60，触发借行）
        text = l1 + l2 + l3
        blocks = self.assert_invariants(text)
        rewrites = [b for b in blocks if b.is_rewrite]
        self.assertEqual(len(rewrites), 2)
        self.assertGreaterEqual(rewrites[0].estimated_tokens, 200)
        self.assertGreaterEqual(rewrites[-1].estimated_tokens, 60)
        self.assertTrue(rewrites[-1].text.startswith("文"))  # 尾块借到了前一块的最后一行

    def test_short_text_not_rewritten(self):
        for text in [
            "短短一句话。\n",
            "这是一段大约五十个字左右的简短文本，用于测试不足六十token时是否原样返回。\n",
        ]:
            blocks = parse_blocks(text)
            self.assertEqual("".join(b.text for b in blocks), text)
            self.assertTrue(all(not b.is_rewrite for b in blocks), text)
        # 长文里不足 100 token 的正文区域同样不重写
        text = "# 标题\n\n短段。\n\n## 小节\n\n" + "长段内容。" * 30 + "\n"
        blocks = self.assert_invariants(text)
        passes = [b.text for b in blocks if not b.is_rewrite]
        self.assertTrue(any("短段。" in p for p in passes), passes)

    def test_decimal_point_not_split(self):
        text = "数值 3.14159 与 2.71828 是近似值。\n" * 30
        self.assert_invariants(text)

    def test_30k_mixed_text(self):
        para = "随着人工智能技术的快速发展，越来越多的企业开始尝试将大语言模型融入日常业务流程。" * 3
        parts = ["# 长文标题\n\n"]
        for i in range(260):
            parts.append(f"## 第{i}节\n\n{para}\n\n")
            if i % 10 == 0:
                parts.append("$$\n\\sum_{i=1}^{n} i = \\frac{n(n+1)}{2}\n$$\n\n")
                parts.append("| 列A | 列B |\n| --- | --- |\n| 1 | 2 |\n\n")
                parts.append("![配图](https://example.com/x.png)\n\n")
        text = "".join(parts)
        self.assertGreaterEqual(len(text), 30000)
        blocks = self.assert_invariants(text)
        passes = "".join(b.text for b in blocks if not b.is_rewrite)
        self.assertIn("# 长文标题\n", passes)
        self.assertIn("\\sum_{i=1}^{n} i", passes)
        self.assertIn("| 列A | 列B |\n| --- | --- |\n| 1 | 2 |\n", passes)
        self.assertIn("![配图](https://example.com/x.png)\n", passes)


if __name__ == "__main__":
    unittest.main()
