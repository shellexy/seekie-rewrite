import contextlib
import http.client
import io
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from seekie_rewrite.chunking import estimated_tokens, parse_blocks
from seekie_rewrite.server import make_server
from seekie_rewrite.store import Store

PRESET = "TESTPRESET商务严谨"
# 超过 100 token 的长行（短文本按新规则不调用 LLM）
LONG_TEXT = "这是一段用于测试重写的长文本内容，包含完整句子。" * 15 + "\n"


class MockLLMHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        self.server.requests.append(payload)
        content = payload["messages"][0]["content"]
        # 提示词格式：预设 + "\n" + 待重写块
        block = content.split("\n", 1)[1] if "\n" in content else content
        out = "【改】" + block
        half = max(1, len(out) // 2)
        chunks = [out[:half], out[half:]]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        for i, ch in enumerate(chunks):
            if self.server.slow_mode and i == 1:
                self.server.first_sent.set()
                self.server.release.wait(timeout=15)
            frame = {"choices": [{"delta": {"content": ch}}]}
            self.wfile.write(f"data: {json.dumps(frame, ensure_ascii=False)}\n\n".encode("utf-8"))
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def start_mock():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), MockLLMHandler)
    srv.daemon_threads = True
    srv.requests = []
    srv.slow_mode = False
    srv.first_sent = threading.Event()
    srv.release = threading.Event()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    return srv, f"http://127.0.0.1:{port}/v1"


class ServerTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mock, mock_base = start_mock()
        self.store = Store(Path(self.tmp.name) / "cfg")
        self.store.save_config(
            {
                "providers": [
                    {
                        "id": "p1",
                        "name": "Mock",
                        "api_base": mock_base,
                        "api_key": "sk-test",
                        "models": ["mock-model"],
                    }
                ],
                "presets": [{"name": "商务严谨", "prompt": PRESET}],
                "selected_provider_id": "p1",
                "selected_model": "mock-model",
                "window": {"width": 1200, "height": 800},
            }
        )
        self.server = make_server(self.store, host="127.0.0.1", port=0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.mock.shutdown()
        self.mock.server_close()
        self.tmp.cleanup()

    def request(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        conn.request(method, path, body=data, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        conn.close()
        return resp.status, raw

    def rewrite_body(self, text, **kw):
        body = {
            "text": text,
            "model": "mock-model",
            "provider_id": "p1",
            "temp": 0.7,
            "top_p": 0.9,
            "preset_name": "商务严谨",
            "prompt": PRESET,
        }
        body.update(kw)
        return body

    def parse_sse(self, raw):
        events = []
        for chunk in raw.split("\n\n"):
            if not chunk.strip():
                continue
            event, data = None, None
            for line in chunk.splitlines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data = json.loads(line[5:].strip())
            events.append((event, data))
        return events


class RewriteFlowTest(ServerTestBase):
    def test_full_rewrite_log_and_turn(self):
        text = (
            "# 标题\n\n"
            + LONG_TEXT
            + "\n$$\nx=1\n$$\n\n"
            "| A | B |\n| --- | --- |\n| 1 | 2 |\n\n"
            + LONG_TEXT
        )
        status, raw = self.request("POST", "/api/rewrite", self.rewrite_body(text))
        self.assertEqual(status, 200, raw)
        events = self.parse_sse(raw)
        kinds = [e for e, _ in events]
        self.assertIn("done", kinds)
        done = next(d for e, d in events if e == "done")

        # Mock 实际收到的每个请求：预设在前，且块在 200–550 token 允许范围内
        self.assertGreater(len(self.mock.requests), 0)
        for req in self.mock.requests:
            content = req["messages"][0]["content"]
            self.assertTrue(content.startswith(PRESET + "\n"), content[:50])
            self.assertLessEqual(estimated_tokens(content[len(PRESET) + 1 :]), 550)
            self.assertEqual(req["temperature"], 0.7)
            self.assertEqual(req["top_p"], 0.9)
            self.assertTrue(req["stream"])

        # 期望输出：透传块原样，待重写块加前缀
        expected = "".join(
            b.text if not b.is_rewrite else "【改】" + b.text for b in parse_blocks(text)
        )
        self.assertEqual(done["output"], expected)
        self.assertIn("# 标题\n", done["output"])
        self.assertIn("$$\nx=1\n$$\n", done["output"])
        self.assertIn("| A | B |\n| --- | --- |\n| 1 | 2 |\n", done["output"])

        # log.jsonl：恰好一行、五字段、input 提示词在原文前
        lines = Path(self.store.log_path).read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        record = json.loads(lines[0])
        self.assertEqual(set(record.keys()), {"model", "temp", "top_p", "input", "output"})
        self.assertEqual(record["model"], "mock-model")
        self.assertEqual(record["temp"], 0.7)
        self.assertEqual(record["top_p"], 0.9)
        self.assertEqual(record["input"], PRESET + "\n" + text)
        self.assertEqual(record["output"], expected)

        # SQLite：会话标题取首行，turn 可查，offset/length 指向该行
        sessions = self.store.list_sessions()
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["title"], "标题")
        turns = self.store.list_turns(sessions[0]["id"])
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["raw_input"], text)
        self.assertEqual(turns[0]["output"], expected)
        self.assertEqual(turns[0]["log_offset"], 0)
        self.assertEqual(turns[0]["log_length"], len(lines[0].encode("utf-8")) + 1)

        # block_spans：输入/输出两个维度都完整划分原文与输出，kind 与切块一致
        spans = turns[0]["block_spans"]
        self.assertIsNotNone(spans)
        self.assertEqual([s["k"] for s in spans], [b.kind for b in parse_blocks(text)])
        self.assertEqual("".join(text[s["i0"]:s["i1"]] for s in spans), text)
        self.assertEqual("".join(expected[s["o0"]:s["o1"]] for s in spans), expected)
        for s in spans:
            if s["k"] == "rewrite":
                self.assertEqual(expected[s["o0"]:s["o1"]], "【改】" + text[s["i0"]:s["i1"]])

    def test_sessions_and_soft_delete_keep_log(self):
        status, raw = self.request("POST", "/api/sessions", {"title": "新会话", "preset_name": "商务严谨"})
        self.assertEqual(status, 201, raw)
        sid = json.loads(raw)["id"]
        status, raw = self.request(
            "POST", "/api/rewrite", self.rewrite_body("一段正文。\n", session_id=sid)
        )
        self.assertEqual(status, 200, raw)
        log_before = Path(self.store.log_path).read_bytes()

        status, data = self.request("GET", f"/api/sessions/{sid}/turns")
        turn = json.loads(data)["turns"][0]
        status, _ = self.request("DELETE", f"/api/turns/{turn['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(self.store.list_turns(sid), [])
        self.assertEqual(Path(self.store.log_path).read_bytes(), log_before)  # 日志不被删改

        status, _ = self.request("DELETE", f"/api/sessions/{sid}")
        self.assertEqual(status, 200)
        self.assertEqual(self.store.list_sessions(), [])
        self.assertEqual(Path(self.store.log_path).read_bytes(), log_before)

    def test_chunk_preview_endpoint(self):
        status, raw = self.request("POST", "/api/chunk-preview", {"text": "# T\n\n正文。\n"})
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertTrue(any(b["kind"] == "passthrough" for b in data["blocks"]))
        self.assertTrue(all(b["estimated_tokens"] < 512 for b in data["blocks"] if b["kind"] == "rewrite"))

    def test_validation_errors(self):
        status, raw = self.request("POST", "/api/rewrite", self.rewrite_body(""))
        self.assertEqual(status, 400)
        status, raw = self.request(
            "POST", "/api/rewrite", self.rewrite_body("正文", model="不存在的模型", provider_id="")
        )
        self.assertEqual(status, 400)

    def test_config_roundtrip(self):
        status, raw = self.request("GET", "/api/config")
        cfg = json.loads(raw)
        cfg["providers"][0]["name"] = "改名Mock"
        status, raw = self.request("PUT", "/api/config", cfg)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["providers"][0]["name"], "改名Mock")
        self.assertTrue(Path(self.store.config_path).exists())


    def test_short_text_returned_as_is_without_llm_call(self):
        text = "短短一句话。\n"
        status, raw = self.request("POST", "/api/rewrite", self.rewrite_body(text))
        self.assertEqual(status, 200, raw)
        done = next(d for e, d in self.parse_sse(raw) if e == "done")
        self.assertEqual(done["output"], text)
        self.assertEqual(self.mock.requests, [])

    def test_top_p_above_one_and_temp_one_pass_through(self):
        status, raw = self.request(
            "POST", "/api/rewrite",
            self.rewrite_body(LONG_TEXT, temp=1.0, top_p=1.5),
        )
        self.assertEqual(status, 200, raw)
        self.assertEqual(self.mock.requests[-1]["top_p"], 1.5)
        self.assertEqual(self.mock.requests[-1]["temperature"], 1.0)
        record = json.loads(Path(self.store.log_path).read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(record["top_p"], 1.5)
        self.assertEqual(record["temp"], 1.0)

    def test_terminal_debug_output(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            status, raw = self.request("POST", "/api/rewrite", self.rewrite_body("调试输出正文第一句。" * 25 + "\n"))
        self.assertEqual(status, 200, raw)
        out = buf.getvalue()
        self.assertIn("seekie-rewrite LLM 请求", out)
        self.assertIn("模型: mock-model", out)
        self.assertIn("温度: 0.7", out)
        self.assertIn("Top_p: 0.9", out)
        self.assertIn(PRESET + "\n调试输出正文第一句。", out)  # input 全文
        self.assertIn("【改】调试输出正文第一句。", out)  # 流式 output
        self.assertIn("输出完成", out)


class AbortFlowTest(ServerTestBase):
    def test_stop_aborts_and_writes_no_log(self):
        self.mock.slow_mode = True
        text = "一段正文用于测试停止功能，生成到一半就停止它。" * 15 + "\n"

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        body = json.dumps(self.rewrite_body(text), ensure_ascii=False).encode("utf-8")
        conn.request("POST", "/api/rewrite", body=body, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)

        collected = []
        meta_seen = threading.Event()
        job_id = {}

        def reader():
            buf = ""
            while True:
                line = resp.readline()
                if not line:
                    break
                buf += line.decode("utf-8", errors="replace")
                while "\n\n" in buf:
                    block, buf = buf.split("\n\n", 1)
                    event, data = None, None
                    for ln in block.splitlines():
                        if ln.startswith("event:"):
                            event = ln[6:].strip()
                        elif ln.startswith("data:"):
                            data = json.loads(ln[5:].strip())
                    collected.append((event, data))
                    if event == "meta":
                        job_id["id"] = data["job_id"]
                        meta_seen.set()

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        self.assertTrue(meta_seen.wait(timeout=10), "未收到 meta 事件")
        self.assertTrue(self.mock.first_sent.wait(timeout=10), "Mock 未发送首片")

        status, raw = self.request("POST", f"/api/jobs/{job_id['id']}/stop")
        self.assertEqual(status, 200)
        self.mock.release.set()
        t.join(timeout=10)
        conn.close()

        kinds = [e for e, _ in collected]
        self.assertIn("aborted", kinds, collected)
        self.assertNotIn("done", kinds)
        log_path = Path(self.store.log_path)
        if log_path.exists():
            self.assertEqual(log_path.read_text(encoding="utf-8").strip(), "")


class StoreTest(unittest.TestCase):
    def test_append_log_offsets(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "cfg")
            o1, l1 = store.append_log({"model": "m", "temp": 0.7, "top_p": 0.9, "input": "a", "output": "b"})
            o2, l2 = store.append_log({"model": "m", "temp": 0.7, "top_p": 0.9, "input": "é", "output": "b"})
            self.assertEqual(o1, 0)
            self.assertEqual(o2, l1)
            data = Path(store.log_path).read_bytes()
            self.assertEqual(len(data), l1 + l2)
            self.assertEqual(json.loads(data[o2 : o2 + l2].decode("utf-8"))["input"], "é")

    def test_config_default_dir_shape(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "cfg")
            cfg = store.load_config()
            names = [p["name"] for p in cfg["providers"]]
            self.assertIn("本地 Ollama", names)
            self.assertTrue(cfg["presets"])
            self.assertEqual(cfg["default_temp"], 1.0)
            self.assertEqual(cfg["config_version"], 2)

    def test_default_temp_migration_only_once(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "cfg")
            # 模拟 v1 老配置：无 config_version，default_temp 0.7
            v1 = store.load_config()
            v1.pop("config_version", None)
            v1["default_temp"] = 0.7
            store.config_path.write_text(json.dumps(v1), encoding="utf-8")
            migrated = store.load_config()
            self.assertEqual(migrated["default_temp"], 1.0)
            self.assertEqual(migrated["config_version"], 2)
            # v2 配置保留用户后来自选的温度
            v2 = migrated
            v2["default_temp"] = 0.5
            store.config_path.write_text(json.dumps(v2), encoding="utf-8")
            self.assertEqual(store.load_config()["default_temp"], 0.5)

    def test_block_spans_column_migrated_and_roundtrip(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "cfg"
            store = Store(cfg)
            # 模拟旧库：删掉新列后重新打开 Store 应自动补列
            conn = sqlite3.connect(store.db_path)
            conn.execute("ALTER TABLE turns DROP COLUMN block_spans")
            conn.commit()
            conn.close()
            store2 = Store(cfg)
            sess = store2.create_session(title="t")
            spans = [{"k": "rewrite", "i0": 0, "i1": 5, "o0": 0, "o1": 5}]
            turn = store2.add_turn(
                session_id=sess["id"], prompt="p", raw_input="原文abc", output="输出xyz",
                model="m", temp=1.0, top_p=0.9, elapsed_ms=1, log_offset=0, log_length=1,
                block_spans=spans,
            )
            self.assertEqual(store2.get_turn(turn["id"])["block_spans"], spans)
            listed = store2.list_turns(sess["id"])
            self.assertEqual(listed[0]["block_spans"], spans)


if __name__ == "__main__":
    unittest.main()
