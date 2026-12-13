"""OpenAI 兼容协议流式客户端（仅标准库 urllib，无第三方依赖）。

调用 ``POST {api_base}/chat/completions``，``stream: true``，逐行解析 SSE
``data:`` 帧中的 ``choices[0].delta.content``。支持通过 ``abort_event``
中断：检查发生在每个 chunk 到达时，并关闭上游响应。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from threading import Event
from typing import Callable


class LLMError(Exception):
    pass


class Aborted(Exception):
    pass


def _endpoint(api_base: str) -> str:
    base = api_base.rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def _extract_delta(payload: dict) -> str:
    choices = payload.get("choices") or []
    if not choices:
        return ""
    first = choices[0] or {}
    delta = first.get("delta") or {}
    content = delta.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # 少数兼容实现返回分片数组
        return "".join(
            part.get("text", "") if isinstance(part, dict) else str(part)
            for part in content
        )
    msg = first.get("message") or {}
    if isinstance(msg.get("content"), str):
        return msg["content"]
    if isinstance(first.get("text"), str):
        return first["text"]
    return ""


def stream_chat(
    api_base: str,
    api_key: str,
    model: str,
    content: str,
    temp: float,
    top_p: float,
    abort_event: Event,
    on_delta: Callable[[str], None],
    timeout: float = 300.0,
) -> str:
    """流式请求一轮重写，delta 通过回调逐个吐出，返回完整文本。"""
    if not api_base:
        raise LLMError("该服务未配置 api_base，请在模型设置中填写 OpenAI 兼容接口地址。")
    body = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "temperature": temp,
            "top_p": top_p,
            "stream": True,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(_endpoint(api_base), data=body, headers=headers, method="POST")

    parts: list[str] = []
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "application/json" in ctype:
                # 非流式兼容返回（个别本地服务忽略 stream 参数）
                if abort_event.is_set():
                    raise Aborted()
                raw = resp.read().decode("utf-8", errors="replace")
                try:
                    payload = json.loads(raw) if raw.strip() else {}
                except json.JSONDecodeError as e:
                    raise LLMError(f"LLM 服务响应不是合法 JSON：{e}") from e
                if isinstance(payload, dict) and payload.get("error"):
                    raise LLMError(f"LLM 服务错误：{_error_text(payload)}")
                text = _extract_delta(payload) if isinstance(payload, dict) else ""
                if text:
                    parts.append(text)
                    on_delta(text)
                return "".join(parts)

            while True:
                if abort_event.is_set():
                    raise Aborted()
                raw_line = resp.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or line.startswith(":"):
                    continue
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    payload = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if isinstance(payload, dict) and payload.get("error"):
                    raise LLMError(f"LLM 服务错误：{_error_text(payload)}")
                text = _extract_delta(payload) if isinstance(payload, dict) else ""
                if text:
                    if abort_event.is_set():
                        raise Aborted()
                    parts.append(text)
                    on_delta(text)
    except Aborted:
        raise
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", errors="replace")[:500]
        except Exception:
            detail = ""
        raise LLMError(f"LLM 服务返回 HTTP {e.code}：{detail.strip() or e.reason}") from e
    except urllib.error.URLError as e:
        raise LLMError(f"无法连接 LLM 服务（{api_base}）：{e.reason}") from e
    except (TimeoutError, OSError) as e:
        if abort_event.is_set():
            raise Aborted() from e
        raise LLMError(f"LLM 请求失败：{e}") from e
    return "".join(parts)


def _error_text(payload: dict) -> str:
    err = payload.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or err)
    return str(err or payload)[:500]


__all__ = ["Aborted", "LLMError", "stream_chat"]
