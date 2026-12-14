"""本地 HTTP + SSE 服务（同源，避免浏览器 CORS）。

职责：静态前端、config/sessions/turns API、切块调度、OpenAI 兼容协议
流式转发、完成整轮后写 log.jsonl + SQLite。未完成（停止/出错）的任务
不写入 log.jsonl、不落 turns。
"""

from __future__ import annotations

import json
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Lock

from .chunking import compose_prompt, parse_blocks
from .llm import Aborted, LLMError, stream_chat
from .store import Store

FRONTEND_DIR = Path(__file__).resolve().parent / "frontend"

# 终端调试输出锁：并发任务的请求头/增量片段分次写入，避免单次 write 被撕碎；
# 不锁整个请求过程（那会把并发串行化）。
_stdout_lock = Lock()


def _term_write(text: str) -> None:
    with _stdout_lock:
        sys.stdout.write(text)
        sys.stdout.flush()


class _Job:
    def __init__(self, job_id: str):
        self.id = job_id
        self.abort = Event()


class RewriteServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, store: Store):
        self.store = store
        self.jobs: dict[str, _Job] = {}
        self.jobs_lock = Lock()
        super().__init__(address, _Handler)

    def register_job(self, job: _Job) -> None:
        with self.jobs_lock:
            self.jobs[job.id] = job

    def unregister_job(self, job: _Job) -> None:
        with self.jobs_lock:
            if self.jobs.get(job.id) is job:
                del self.jobs[job.id]


def make_server(store: Store, host: str = "127.0.0.1", port: int = 0) -> RewriteServer:
    return RewriteServer((host, port), store)


def _block_debug(blocks) -> list[dict]:
    return [
        {
            "index": i,
            "kind": b.kind,
            "estimated_tokens": round(b.estimated_tokens, 1),
            "chars": len(b.text),
            "preview": b.text[:80],
        }
        for i, b in enumerate(blocks)
    ]


class _Handler(BaseHTTPRequestHandler):
    server: RewriteServer  # type: ignore[assignment]
    protocol_version = "HTTP/1.1"

    # --- 基础工具 ---
    def log_message(self, fmt, *args):  # noqa: A003 - 静默默认访问日志
        pass

    def _send_json(self, status: int, obj) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw:
            return {}
        obj = json.loads(raw.decode("utf-8"))
        return obj if isinstance(obj, dict) else {}

    def _sse_send(self, event: str, obj) -> None:
        line = f"event: {event}\ndata: {json.dumps(obj, ensure_ascii=False)}\n\n".encode("utf-8")
        self.wfile.write(line)
        self.wfile.flush()

    # --- 路由 ---
    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,PUT,PATCH,DELETE,OPTIONS")
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        store: Store = self.server.store
        if path == "/api/health":
            return self._send_json(200, {"ok": True, "app": "seekie-rewrite"})
        if path == "/api/config":
            return self._send_json(200, store.load_config())
        if path == "/api/sessions":
            return self._send_json(200, {"sessions": store.list_sessions()})
        if path.startswith("/api/sessions/") and path.endswith("/turns"):
            sid = path[len("/api/sessions/") : -len("/turns")]
            if store.get_session(sid) is None:
                return self._send_json(404, {"error": "会话不存在"})
            return self._send_json(200, {"turns": store.list_turns(sid)})
        return self._serve_static(path)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        store: Store = self.server.store
        try:
            if path == "/api/sessions":
                body = self._read_json()
                sess = store.create_session(
                    title=str(body.get("title") or "新会话"),
                    preset_name=str(body.get("preset_name") or ""),
                )
                return self._send_json(201, sess)
            if path == "/api/chunk-preview":
                body = self._read_json()
                text = str(body.get("text") or "")
                blocks = parse_blocks(text)
                return self._send_json(
                    200,
                    {
                        "blocks": _block_debug(blocks),
                        "rewrite_blocks": sum(1 for b in blocks if b.is_rewrite),
                    },
                )
            if path.startswith("/api/jobs/") and path.endswith("/stop"):
                job_id = path[len("/api/jobs/") : -len("/stop")]
                with self.server.jobs_lock:
                    job = self.server.jobs.get(job_id)
                if job is not None:
                    job.abort.set()
                return self._send_json(200, {"ok": True})
            if path == "/api/rewrite":
                return self._handle_rewrite()
        except json.JSONDecodeError as e:
            return self._send_json(400, {"error": f"请求 JSON 无效：{e}"})
        except Exception as e:  # pragma: no cover - 兜底
            return self._send_json(500, {"error": f"服务器错误：{e}"})
        return self._send_json(404, {"error": "未找到接口"})

    def do_PUT(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/config":
            try:
                cfg = self._read_json()
                saved = self.server.store.save_config(cfg)
                return self._send_json(200, saved)
            except json.JSONDecodeError as e:
                return self._send_json(400, {"error": f"请求 JSON 无效：{e}"})
        return self._send_json(404, {"error": "未找到接口"})

    def do_PATCH(self):
        path = self.path.split("?", 1)[0]
        try:
            if path.startswith("/api/sessions/"):
                sid = path[len("/api/sessions/") :]
                body = self._read_json()
                sess = self.server.store.update_session(
                    sid,
                    title=str(body["title"]) if "title" in body else None,
                    preset_name=str(body["preset_name"]) if "preset_name" in body else None,
                )
                if sess is None:
                    return self._send_json(404, {"error": "会话不存在"})
                return self._send_json(200, sess)
        except json.JSONDecodeError as e:
            return self._send_json(400, {"error": f"请求 JSON 无效：{e}"})
        return self._send_json(404, {"error": "未找到接口"})

    def do_DELETE(self):
        path = self.path.split("?", 1)[0]
        if path.startswith("/api/sessions/"):
            sid = path[len("/api/sessions/") :]
            ok = self.server.store.delete_session(sid)
            return self._send_json(200 if ok else 404, {"ok": ok})
        if path.startswith("/api/turns/"):
            tid = path[len("/api/turns/") :]
            ok = self.server.store.delete_turn(tid)
            return self._send_json(200 if ok else 404, {"ok": ok})
        return self._send_json(404, {"error": "未找到接口"})

    def _serve_static(self, path: str) -> None:
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        target = (FRONTEND_DIR / rel).resolve()
        if FRONTEND_DIR.resolve() not in target.parents and target != FRONTEND_DIR.resolve():
            return self._send_json(404, {"error": "未找到文件"})
        if not target.is_file():
            return self._send_json(404, {"error": "未找到文件"})
        types = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "text/javascript; charset=utf-8",
            ".svg": "image/svg+xml",
        }
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", types.get(target.suffix, "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    # --- 流式重写主流程 ---
    def _handle_rewrite(self) -> None:
        store: Store = self.server.store
        try:
            body = self._read_json()
        except json.JSONDecodeError as e:
            return self._send_json(400, {"error": f"请求 JSON 无效：{e}"})

        text = body.get("text")
        if not isinstance(text, str) or text == "":
            return self._send_json(400, {"error": "没有可重写的文本。"})
        model = str(body.get("model") or "")
        if not model:
            return self._send_json(400, {"error": "未选择模型，请先在模型设置中配置模型列表。"})

        cfg = store.load_config()
        provider = None
        pid = str(body.get("provider_id") or "")
        if pid:
            provider = next((p for p in cfg["providers"] if p["id"] == pid), None)
        if provider is None:
            provider = next(
                (p for p in cfg["providers"] if model in (p.get("models") or [])),
                None,
            )
        if provider is None:
            return self._send_json(
                400, {"error": f"模型「{model}」未归属于任何已配置服务，请在模型设置中检查 api_base 与模型列表。"}
            )

        try:
            temp = float(body.get("temp", cfg.get("default_temp", 0.7)))
            top_p = float(body.get("top_p", cfg.get("default_top_p", 0.9)))
        except (TypeError, ValueError):
            return self._send_json(400, {"error": "温度 / Top_p 参数无效。"})
        temp = min(max(temp, 0.0), 2.0)
        top_p = min(max(top_p, 0.0), 1.5)

        preset_name = str(body.get("preset_name") or "")
        prompt = body.get("prompt")
        if not isinstance(prompt, str):
            preset = next(
                (p for p in cfg["presets"] if p.get("name") == preset_name), None
            )
            prompt = str(preset["prompt"]) if preset else ""
        if not preset_name:
            preset = next(
                (p for p in cfg["presets"] if p.get("prompt") == prompt), None
            )
            preset_name = str(preset["name"]) if preset else ""

        session_id = str(body.get("session_id") or "")
        session = store.get_session(session_id) if session_id else None

        blocks = parse_blocks(text)
        job = _Job(uuid.uuid4().hex)
        self.server.register_job(job)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True  # SSE 无 Content-Length，处理完即关闭以便前端读到 EOF

        started = time.monotonic()
        output_parts: list[str] = []
        try:
            self._sse_send(
                "meta",
                {
                    "job_id": job.id,
                    "total_blocks": len(blocks),
                    "blocks": _block_debug(blocks),
                },
            )
            for idx, block in enumerate(blocks):
                if job.abort.is_set():
                    raise Aborted()
                self._sse_send(
                    "block_start",
                    {
                        "index": idx,
                        "total": len(blocks),
                        "kind": block.kind,
                        "estimated_tokens": round(block.estimated_tokens, 1),
                    },
                )
                if not block.is_rewrite:
                    output_parts.append(block.text)
                    self._sse_send(
                        "delta", {"index": idx, "kind": block.kind, "text": block.text}
                    )
                else:
                    content = compose_prompt(prompt, block.text)

                    # 终端调试信息：每次 LLM 请求打印模型/温度/top_p/input，随后流式打印 output
                    _term_write(
                        "\n===== seekie-rewrite LLM 请求 ====="
                        f" job={job.id[:8]} block={idx + 1}/{len(blocks)}\n"
                        f"模型: {model}\n"
                        f"温度: {temp}  Top_p: {top_p}\n"
                        f"预设: {preset_name or '(无)'}\n"
                        "----- input -----\n"
                        f"{content}\n"
                        "----- output (流式) -----\n"
                    )

                    def on_delta(d: str, _idx: int = idx) -> None:
                        _term_write(d)
                        self._sse_send("delta", {"index": _idx, "kind": "rewrite", "text": d})

                    try:
                        result = stream_chat(
                            api_base=str(provider.get("api_base") or ""),
                            api_key=str(provider.get("api_key") or ""),
                            model=model,
                            content=content,
                            temp=temp,
                            top_p=top_p,
                            abort_event=job.abort,
                            on_delta=on_delta,
                        )
                    except (Aborted, LLMError) as e:
                        _term_write(f"\n[输出中断: {type(e).__name__}: {e}]\n===== LLM 请求结束 =====\n")
                        raise
                    _term_write(f"\n[输出完成 共 {len(result)} 字]\n===== LLM 请求结束 =====\n")
                    output_parts.append(result)
                self._sse_send("block_done", {"index": idx})

            if job.abort.is_set():
                raise Aborted()

            elapsed_ms = int((time.monotonic() - started) * 1000)
            full_output = "".join(output_parts)
            log_record = {
                "model": model,
                "temp": temp,
                "top_p": top_p,
                "input": compose_prompt(prompt, text),
                "output": full_output,
            }
            log_offset, log_length = store.append_log(log_record)

            if session is None:
                session = store.create_session(title="新会话", preset_name=preset_name)
                session_id = str(session["id"])
            elif preset_name:
                store.update_session(session_id, preset_name=preset_name)

            # 块边界 spans：每块输入/输出字符偏移（供前端渲染块分隔线，纯视觉）
            spans = []
            _in_off = 0
            _out_off = 0
            for _blk, _out_part in zip(blocks, output_parts):
                spans.append({
                    "k": _blk.kind,
                    "i0": _in_off, "i1": _in_off + len(_blk.text),
                    "o0": _out_off, "o1": _out_off + len(_out_part),
                })
                _in_off += len(_blk.text)
                _out_off += len(_out_part)

            turn = store.add_turn(
                session_id=session_id,
                prompt=prompt,
                raw_input=text,
                output=full_output,
                model=model,
                temp=temp,
                top_p=top_p,
                elapsed_ms=elapsed_ms,
                log_offset=log_offset,
                log_length=log_length,
                block_spans=spans,
            )
            self._sse_send(
                "done",
                {
                    "job_id": job.id,
                    "session_id": session_id,
                    "turn_id": turn["id"],
                    "elapsed_ms": elapsed_ms,
                    "output": full_output,
                    "log_offset": log_offset,
                    "log_length": log_length,
                },
            )
        except Aborted:
            try:
                self._sse_send("aborted", {"job_id": job.id})
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
        except LLMError as e:
            try:
                self._sse_send("error", {"job_id": job.id, "message": str(e)})
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
        except (BrokenPipeError, ConnectionResetError, OSError):
            job.abort.set()  # 客户端已断开：视为停止，不写日志
        finally:
            self.server.unregister_job(job)


__all__ = ["FRONTEND_DIR", "RewriteServer", "make_server"]
