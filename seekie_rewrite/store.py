"""配置（config.json）、会话状态（SQLite）与语料日志（JSONL）存储。

- 配置目录默认 ``~/.config/seekie-rewrite/``（可用环境变量
  ``SEEKIE_REWRITE_HOME`` 或构造参数覆盖，便于测试）。
- ``log.jsonl`` 每行严格为 ``{model, temp, top_p, input, output}``，
  整轮完成后原子追加（单次 write + fsync），且不被删卡片操作修改。
- SQLite ``state.sqlite3`` 保存 sessions / turns，删卡片/删会话仅软删除标记。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime
from pathlib import Path


def default_config_dir() -> Path:
    override = os.environ.get("SEEKIE_REWRITE_HOME")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "seekie-rewrite"
    return Path.home() / ".config" / "seekie-rewrite"


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _new_id() -> str:
    return uuid.uuid4().hex


def _default_presets() -> list[dict]:
    return [
        {
            "name": "商务严谨",
            "prompt": (
                "你是一位专业的文字编辑。请在保持原文核心含义、事实与结构不变的前提下，"
                "对下面的文本进行润色重写：语言正式、严谨、流畅，用词准确，避免口语化表达；"
                "保留原文中的专有名词、数字与引用。直接输出重写后的文本，不要添加任何解释、说明或额外标题。"
            ),
        },
        {
            "name": "专业学术风",
            "prompt": (
                "你是一位学术文字编辑。请在保持原文核心含义、论证结构与术语准确不变的前提下，"
                "对下面的文本进行学术化润色：表达规范、逻辑严密、句式严谨。"
                "直接输出重写后的文本，不要添加任何解释、说明或额外标题。"
            ),
        },
        {
            "name": "通俗流畅",
            "prompt": (
                "你是一位文字编辑。请在保持原文核心含义不变的前提下，对下面的文本进行通俗化润色重写："
                "语言自然流畅、易于理解，删繁就简。直接输出重写后的文本，不要添加任何解释或额外标题。"
            ),
        },
        {
            "name": "极简精炼",
            "prompt": (
                "你是一位文字编辑。请在保持原文核心含义不变的前提下，对下面的文本进行精炼重写："
                "删去冗余表述，保留全部关键信息，句子更短更准。"
                "直接输出重写后的文本，不要添加任何解释或额外标题。"
            ),
        },
    ]


def _default_config() -> dict:
    ollama_id = _new_id()
    return {
        "providers": [
            {
                "id": ollama_id,
                "name": "本地 Ollama",
                "api_base": "http://127.0.0.1:11434/v1",
                "api_key": "",
                "models": ["qwen3.5:4b"],
            },
            {
                "id": _new_id(),
                "name": "OpenAI",
                "api_base": "https://api.openai.com/v1",
                "api_key": "",
                "models": ["gpt-6.3-astra"],
            },
            {
                "id": _new_id(),
                "name": "DeepSeek",
                "api_base": "https://api.deepseek.com/v1",
                "api_key": "",
                "models": ["deepseek-flash"],
            },
        ],
        "presets": _default_presets(),
        "selected_provider_id": ollama_id,
        "selected_model": "llama3.1",
        "default_temp": 1.0,
        "default_top_p": 0.9,
        "config_version": 2,
        "window": {"width": 1440, "height": 860},
    }


def _normalize_config(raw: dict) -> dict:
    cfg = _default_config() if not isinstance(raw, dict) else dict(raw)
    # 一次性迁移 v1 -> v2：默认温度改为 1.0。v1 配置文件没有 config_version，
    # 首次加载即迁移；迁移后写入的 v2 配置保留用户之后自选的温度值。
    try:
        version = int(cfg.get("config_version") or 1)
    except (TypeError, ValueError):
        version = 1
    if version < 2:
        cfg["default_temp"] = 1.0
    cfg["config_version"] = 2
    providers = []
    for p in cfg.get("providers") or []:
        if not isinstance(p, dict):
            continue
        models = p.get("models") or []
        if isinstance(models, str):
            models = [m.strip() for m in models.splitlines() if m.strip()]
        providers.append(
            {
                "id": str(p.get("id") or _new_id()),
                "name": str(p.get("name") or "未命名服务"),
                "api_base": str(p.get("api_base") or ""),
                "api_key": str(p.get("api_key") or ""),
                "models": [str(m) for m in models],
            }
        )
    if not providers:
        providers = _default_config()["providers"]
    presets = []
    for pr in cfg.get("presets") or []:
        if isinstance(pr, dict):
            presets.append(
                {"name": str(pr.get("name") or "预设"), "prompt": str(pr.get("prompt") or "")}
            )
        elif isinstance(pr, str):
            presets.append({"name": pr, "prompt": ""})
    if not presets:
        presets = _default_presets()
    cfg["providers"] = providers
    cfg["presets"] = presets
    cfg.setdefault("selected_provider_id", providers[0]["id"])
    cfg.setdefault("selected_model", providers[0]["models"][0] if providers[0]["models"] else "")
    window = cfg.get("window") if isinstance(cfg.get("window"), dict) else {}
    cfg["window"] = {
        "width": int(window.get("width") or 1440),
        "height": int(window.get("height") or 860),
    }
    if window.get("x") is not None:
        cfg["window"]["x"] = int(window["x"])
    if window.get("y") is not None:
        cfg["window"]["y"] = int(window["y"])
    return cfg


def title_from_text(text: str, limit: int = 24) -> str:
    for line in text.splitlines():
        s = line.strip().lstrip("#").strip()
        if s:
            return s[:limit]
    return "新会话"


class Store:
    def __init__(self, config_dir: Path | str | None = None):
        self.dir = Path(config_dir).expanduser() if config_dir else default_config_dir()
        self.dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.dir / "config.json"
        self.db_path = self.dir / "state.sqlite3"
        self.log_path = self.dir / "log.jsonl"
        self._lock = threading.RLock()
        self._init_db()

    # ---------- config.json ----------
    def load_config(self) -> dict:
        with self._lock:
            if not self.config_path.exists():
                cfg = _default_config()
                self._save_config_locked(cfg)
                return cfg
            try:
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                backup = self.config_path.with_suffix(
                    f".json.bak-{datetime.now().strftime('%Y%m%d%H%M%S')}"
                )
                try:
                    self.config_path.replace(backup)
                except OSError:
                    pass
                cfg = _default_config()
                self._save_config_locked(cfg)
                return cfg
            return _normalize_config(raw if isinstance(raw, dict) else {})

    def save_config(self, cfg: dict) -> dict:
        with self._lock:
            normalized = _normalize_config(cfg)
            self._save_config_locked(normalized)
            return normalized

    def _save_config_locked(self, cfg: dict) -> None:
        tmp = self.config_path.with_name(f".config.json.tmp-{os.getpid()}")
        data = json.dumps(cfg, ensure_ascii=False, indent=2).encode("utf-8")
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.config_path)
        self._fsync_dir()

    def update_window(self, width: int, height: int, x: int | None = None, y: int | None = None) -> None:
        with self._lock:
            cfg = self.load_config()
            win = {"width": int(width), "height": int(height)}
            if x is not None:
                win["x"] = int(x)
            if y is not None:
                win["y"] = int(y)
            cfg["window"] = win
            self._save_config_locked(_normalize_config(cfg))

    def _fsync_dir(self) -> None:
        try:
            fd = os.open(self.dir, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass

    # ---------- SQLite ----------
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    preset_name TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    deleted INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS turns (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    log_offset INTEGER,
                    log_length INTEGER,
                    prompt TEXT NOT NULL DEFAULT '',
                    raw_input TEXT NOT NULL,
                    output TEXT NOT NULL,
                    model TEXT NOT NULL DEFAULT '',
                    temp REAL,
                    top_p REAL,
                    elapsed_ms INTEGER,
                    created_at TEXT NOT NULL,
                    deleted INTEGER NOT NULL DEFAULT 0,
                    block_spans TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_turns_session ON turns(session_id, created_at);
                """
            )
            # 迁移：旧库 turns 表补 block_spans 列（块边界 spans 的 JSON，旧记录为 NULL）
            cols = {row[1] for row in conn.execute("PRAGMA table_info(turns)")}
            if "block_spans" not in cols:
                conn.execute("ALTER TABLE turns ADD COLUMN block_spans TEXT")

    def create_session(self, title: str = "新会话", preset_name: str = "") -> dict:
        sid = _new_id()
        now = _now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO sessions(id,title,preset_name,created_at,updated_at) VALUES(?,?,?,?,?)",
                (sid, title or "新会话", preset_name or "", now, now),
            )
        return self.get_session(sid) or {}

    def get_session(self, session_id: str) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE id=? AND deleted=0", (session_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_sessions(self) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT s.*,
                       (SELECT t.raw_input FROM turns t
                         WHERE t.session_id=s.id AND t.deleted=0
                         ORDER BY t.created_at DESC, t.rowid DESC LIMIT 1) AS preview,
                       (SELECT COUNT(*) FROM turns t
                         WHERE t.session_id=s.id AND t.deleted=0) AS turn_count
                FROM sessions s
                WHERE s.deleted=0
                ORDER BY s.updated_at DESC, s.rowid DESC
                """
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            preview = (d.pop("preview") or "").replace("\n", " ").strip()
            d["preview"] = preview[:60]
            out.append(d)
        return out

    def update_session(self, session_id: str, title: str | None = None, preset_name: str | None = None) -> dict | None:
        with self._lock, self._connect() as conn:
            if title is not None:
                conn.execute("UPDATE sessions SET title=? WHERE id=? AND deleted=0", (title, session_id))
            if preset_name is not None:
                conn.execute(
                    "UPDATE sessions SET preset_name=? WHERE id=? AND deleted=0",
                    (preset_name, session_id),
                )
            conn.execute(
                "UPDATE sessions SET updated_at=? WHERE id=? AND deleted=0",
                (_now_iso(), session_id),
            )
        return self.get_session(session_id)

    def delete_session(self, session_id: str) -> bool:
        """软删除会话及其轮次；log.jsonl 历史行原样保留。"""
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE sessions SET deleted=1 WHERE id=? AND deleted=0", (session_id,)
            )
            conn.execute("UPDATE turns SET deleted=1 WHERE session_id=?", (session_id,))
            return cur.rowcount > 0

    def add_turn(
        self,
        *,
        session_id: str,
        prompt: str,
        raw_input: str,
        output: str,
        model: str,
        temp: float,
        top_p: float,
        elapsed_ms: int,
        log_offset: int | None,
        log_length: int | None,
        block_spans: list | None = None,
    ) -> dict:
        tid = _new_id()
        now = _now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO turns(id,session_id,log_offset,log_length,prompt,raw_input,output,
                                  model,temp,top_p,elapsed_ms,created_at,deleted,block_spans)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,0,?)
                """,
                (tid, session_id, log_offset, log_length, prompt, raw_input, output,
                 model, temp, top_p, elapsed_ms, now,
                 json.dumps(block_spans, ensure_ascii=False) if block_spans is not None else None),
            )
            conn.execute(
                "UPDATE sessions SET updated_at=? WHERE id=?", (now, session_id)
            )
            row = conn.execute("SELECT title FROM sessions WHERE id=?", (session_id,)).fetchone()
            if row and (not row["title"] or row["title"] == "新会话"):
                conn.execute(
                    "UPDATE sessions SET title=? WHERE id=?",
                    (title_from_text(raw_input), session_id),
                )
        return self.get_turn(tid) or {}

    @staticmethod
    def _turn_dict(row) -> dict:
        d = dict(row)
        raw = d.get("block_spans")
        if isinstance(raw, str):
            try:
                d["block_spans"] = json.loads(raw)
            except Exception:
                d["block_spans"] = None
        return d

    def get_turn(self, turn_id: str) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM turns WHERE id=?", (turn_id,)).fetchone()
        return self._turn_dict(row) if row else None

    def list_turns(self, session_id: str) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM turns
                WHERE session_id=? AND deleted=0
                ORDER BY created_at ASC, rowid ASC
                """,
                (session_id,),
            ).fetchall()
        return [self._turn_dict(r) for r in rows]

    def delete_turn(self, turn_id: str) -> bool:
        """软删除单轮展示记录；log.jsonl 不动。"""
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE turns SET deleted=1 WHERE id=? AND deleted=0", (turn_id,)
            )
        return cur.rowcount > 0

    # ---------- log.jsonl ----------
    def append_log(self, record: dict) -> tuple[int, int]:
        """原子追加一行（单次 write + fsync），返回 (offset, length_bytes)。"""
        line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        with self._lock:
            offset = self.log_path.stat().st_size if self.log_path.exists() else 0
            with open(self.log_path, "ab") as f:
                f.write(line)
                f.flush()
                os.fsync(f.fileno())
            return offset, len(line)


__all__ = ["Store", "default_config_dir", "title_from_text"]
