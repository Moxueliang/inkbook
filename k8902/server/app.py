#!/usr/bin/env python3
"""「来自爱的信」K8902 本地 MVP 服务端（Flask + SQLite）。

这是 docs/03 协议草案的一个最小可跑子集，只用于本地/自托管演示：
- 设备用 IMEI（device_id）+ Bearer token 拉取下一封待显示的信；
- 发信人通过投信链接 /send/<invite_token> 写 1–60 字的信；
- 服务端用 render.py 渲染成 K8902 的 172800 字节 6 色点阵 .bin 供设备下载；
- 设备显示成功后 POST ack。
- 本机回环管理 API（/api/v1/admin/devices/<device_id>/queue）供 Flash Web 服务端
  代理查看/编辑/删除最近 10 封新信环形队列（默认只绑定 127.0.0.1:5002，无 CORS）。

不包含：生产级鉴权、多用户/账号体系、漂流瓶审核后台、限流、HTTPS 终止、消息定时/过期等。
"""
from __future__ import annotations

import argparse
import hmac
import os
import re
import secrets
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from flask import (
    Flask,
    current_app,
    g,
    jsonify,
    render_template,
    render_template_string,
    request,
    send_file,
)

from render import (
    FRAME_BYTES,
    FontError,
    LETTER_BASE_FONT_SIZE,
    LETTER_MAX_FONT_SIZE,
    LETTER_MIN_FONT_SIZE,
    MAX_LABEL_CHARS,
    MAX_LONG_TEXT_CHARS,
    MAX_TITLE_CHARS,
    ONE_PAGE_MAX_CHARS,
    RenderError,
    normalize_title,
    render_pages,
    validate_long_text,
)
import admin_queue
import queue_state

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DATA_DIR = BASE_DIR / "data"
DEFAULT_DEVICE_ID = "860000000000001"  # 15 位示例 IMEI，真机由 hmeta.devid() 得到
DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

# 只做最基础的礼貌过滤；生产级内容审核不在此 MVP 范围内。
SENSITIVE_WORDS = (
    "加微信",
    "加我微信",
    "加qq",
    "qq群",
    "代购",
    "刷单",
    "兼职日结",
    "贷款",
    "博彩",
    "赌博",
    "色情",
    "约炮",
    "傻逼",
    "滚蛋",
)
URL_RE = re.compile(r"https?://|www\.", re.IGNORECASE)
VALID_MESSAGE_KINDS = ("message", "note", "daughter")

LANDING_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>来自爱的信 · K8902 本地服务</title>
  <style>
    body { margin: 0; min-height: 100vh; display: grid; place-items: center;
      background: #fbf5ec; color: #3c332d;
      font-family: "Noto Serif SC", "Noto Sans CJK SC", "PingFang SC", "Microsoft YaHei", sans-serif; }
    main { max-width: 520px; padding: 40px 28px; line-height: 1.8; }
    h1 { font-size: 24px; font-weight: 600; margin: 0 0 12px; }
    code { background: #f1e6d8; padding: 2px 6px; border-radius: 4px; }
    p { margin: 8px 0; }
  </style>
</head>
<body>
  <main>
    <h1>来自爱的信 · K8902 本地服务</h1>
    <p>服务正在运行。请用启动日志或 <code>python3 app.py --list</code> 里的投信链接
       <code>/send/&lt;invite_token&gt;</code> 打开投递页。</p>
    <p>设备端接口位于 <code>/api/v1/devices/&lt;device_id&gt;/next</code>；
       本机管理接口位于 <code>/api/v1/admin/devices/&lt;device_id&gt;/queue</code>。</p>
    <p>这是本地 MVP，不包含生产级鉴权、多用户与漂流瓶审核后台。</p>
  </main>
</body>
</html>
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def data_dir_from_env_or_arg(data_dir: str | Path | None = None) -> Path:
    raw = data_dir or os.environ.get("LOVE_DATA_DIR") or DEFAULT_DATA_DIR
    return Path(raw).expanduser().resolve()


def public_base_url(host: str = "127.0.0.1", port: int = 5002) -> str:
    configured = os.environ.get("LOVE_PUBLIC_URL")
    if configured:
        return configured.rstrip("/")
    display_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    return f"http://{display_host}:{port}"


def _connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "images").mkdir(parents=True, exist_ok=True)
    conn = _connect(data_dir / "love.sqlite3")
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS devices (
                id TEXT PRIMARY KEY,
                token TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS invites (
                token TEXT PRIMARY KEY,
                device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                label TEXT NOT NULL DEFAULT '宝贝',
                revoked INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,
                device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                invite_token TEXT,
                from_label TEXT NOT NULL,
                text TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                shown_at TEXT,
                acked_at TEXT,
                kind TEXT NOT NULL DEFAULT 'message',
                title TEXT NOT NULL DEFAULT '',
                page_no INTEGER NOT NULL DEFAULT 1,
                page_count INTEGER NOT NULL DEFAULT 1,
                loop INTEGER NOT NULL DEFAULT 0,
                batch_id TEXT NOT NULL DEFAULT '',
                letter_id TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_messages_device_status
                ON messages(device_id, status, created_at);
            CREATE TABLE IF NOT EXISTS oss_imports (
                oss_key TEXT PRIMARY KEY,
                device_id TEXT NOT NULL,
                source_id TEXT NOT NULL DEFAULT '',
                message_ids TEXT NOT NULL DEFAULT '[]',
                page_count INTEGER NOT NULL DEFAULT 0,
                imported_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_oss_imports_device
                ON oss_imports(device_id);
            CREATE TABLE IF NOT EXISTS outbox_seq (
                device_id TEXT NOT NULL,
                message_id TEXT NOT NULL,
                page_no INTEGER NOT NULL,
                seq INTEGER NOT NULL,
                PRIMARY KEY (device_id, message_id, page_no)
            );
            CREATE INDEX IF NOT EXISTS idx_outbox_seq_device_seq
                ON outbox_seq(device_id, seq);
            CREATE TABLE IF NOT EXISTS inbox_queue (
                device_id TEXT NOT NULL,
                letter_id TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'active',
                position INTEGER NOT NULL DEFAULT 0,
                text TEXT NOT NULL DEFAULT '',
                added_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (device_id, letter_id)
            );
            CREATE INDEX IF NOT EXISTS idx_inbox_queue_device_state
                ON inbox_queue(device_id, state, position);
            """
        )
        # 兼容旧库：按 PRAGMA table_info 检查缺失列后逐列 ALTER TABLE。
        columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
        migrations = (
            ("kind", "TEXT NOT NULL DEFAULT 'message'"),
            ("title", "TEXT NOT NULL DEFAULT ''"),
            ("page_no", "INTEGER NOT NULL DEFAULT 1"),
            ("page_count", "INTEGER NOT NULL DEFAULT 1"),
            ("loop", "INTEGER NOT NULL DEFAULT 0"),
            ("batch_id", "TEXT NOT NULL DEFAULT ''"),
            ("letter_id", "TEXT NOT NULL DEFAULT ''"),
        )
        for name, declaration in migrations:
            if name not in columns:
                conn.execute(f"ALTER TABLE messages ADD COLUMN {name} {declaration}")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_device_loop "
            "ON messages(device_id, loop, status)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_device_letter "
            "ON messages(device_id, letter_id, page_no)"
        )
        queue_state.migrate_queue_state(conn, max_letters=queue_state.MAX_QUEUE_LETTERS)
        conn.commit()
    finally:
        conn.close()


def _new_device_record(conn: sqlite3.Connection, device_id: str, name: str, label: str) -> dict:
    now = utc_now()
    token = "dev_" + secrets.token_urlsafe(24)
    invite_token = "inv_" + secrets.token_urlsafe(18)
    conn.execute(
        "INSERT INTO devices (id, token, name, created_at) VALUES (?, ?, ?, ?)",
        (device_id, token, name, now),
    )
    conn.execute(
        "INSERT INTO invites (token, device_id, label, revoked, created_at) VALUES (?, ?, ?, 0, ?)",
        (invite_token, device_id, label or "宝贝", now),
    )
    conn.commit()
    return {
        "device_id": device_id,
        "device_name": name,
        "device_token": token,
        "invite_token": invite_token,
        "invite_label": label or "宝贝",
    }


def seed_demo_if_empty(data_dir: Path) -> dict | None:
    conn = _connect(data_dir / "love.sqlite3")
    try:
        count = conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
        if count:
            return None
        return _new_device_record(conn, DEFAULT_DEVICE_ID, "示例工牌", "宝贝")
    finally:
        conn.close()


def create_device(data_dir: Path, device_id: str, name: str = "", label: str = "宝贝") -> dict:
    if not DEVICE_ID_RE.match(device_id):
        raise ValueError("device_id 只能包含字母、数字、下划线、点和短横线（1–64 位）。")
    init_db(data_dir)
    conn = _connect(data_dir / "love.sqlite3")
    try:
        exists = conn.execute("SELECT 1 FROM devices WHERE id = ?", (device_id,)).fetchone()
        if exists:
            raise ValueError(f"设备 {device_id} 已存在。")
        return _new_device_record(conn, device_id, name or "我的工牌", label or "宝贝")
    finally:
        conn.close()


def ensure_device(
    data_dir: Path,
    device_id: str,
    name: str = "",
    label: str = "宝贝",
    token: str | None = None,
) -> dict:
    """确保设备存在；不存在则创建设备与投信链接，可选指定 device token。"""
    if not DEVICE_ID_RE.match(device_id):
        raise ValueError("device_id 只能包含字母、数字、下划线、点和短横线（1–64 位）。")
    if token is not None:
        token = token.strip()
        if not token or len(token) > 256 or any(ch.isspace() for ch in token):
            raise ValueError("device token 不能为空，且不能包含空白字符。")
    init_db(data_dir)
    conn = _connect(data_dir / "love.sqlite3")
    try:
        row = conn.execute(
            "SELECT id, token, name FROM devices WHERE id = ?", (device_id,)
        ).fetchone()
        if row is not None:
            invite = conn.execute(
                """
                SELECT token, label FROM invites
                WHERE device_id = ? AND revoked = 0
                ORDER BY created_at ASC, rowid ASC LIMIT 1
                """,
                (device_id,),
            ).fetchone()
            if invite is None:
                invite_token = "inv_" + secrets.token_urlsafe(18)
                invite_label = label or "宝贝"
                conn.execute(
                    "INSERT INTO invites (token, device_id, label, revoked, created_at) "
                    "VALUES (?, ?, ?, 0, ?)",
                    (invite_token, device_id, invite_label, utc_now()),
                )
                conn.commit()
            else:
                invite_token = invite["token"]
                invite_label = invite["label"]
            return {
                "created": False,
                "device_id": device_id,
                "device_name": row["name"],
                "device_token": row["token"],
                "invite_token": invite_token,
                "invite_label": invite_label,
                "token_generated": False,
            }

        now = utc_now()
        device_token = token or ("dev_" + secrets.token_urlsafe(24))
        invite_token = "inv_" + secrets.token_urlsafe(18)
        invite_label = label or "宝贝"
        device_name = name or "我的工牌"
        conn.execute(
            "INSERT INTO devices (id, token, name, created_at) VALUES (?, ?, ?, ?)",
            (device_id, device_token, device_name, now),
        )
        conn.execute(
            "INSERT INTO invites (token, device_id, label, revoked, created_at) "
            "VALUES (?, ?, ?, 0, ?)",
            (invite_token, device_id, invite_label, now),
        )
        conn.commit()
        return {
            "created": True,
            "device_id": device_id,
            "device_name": device_name,
            "device_token": device_token,
            "invite_token": invite_token,
            "invite_label": invite_label,
            "token_generated": token is None,
        }
    finally:
        conn.close()


def render_text_pages(
    text: str, from_label: str, title: str = ""
) -> list[tuple[bytes, str]]:
    """从来信渲染一页或多页大字信笺，返回 [(frame, page_text), ...]。"""
    cleaned = validate_long_text(text)
    clean_title = normalize_title(title)
    pages = render_pages(cleaned, from_label, clean_title)
    return [(page.frame, page.text) for page in pages]


def store_rendered_pages(
    db: sqlite3.Connection,
    images_dir: Path,
    *,
    device_id: str,
    invite_token: str | None,
    rendered: list[tuple[bytes, str]],
    label: str,
    title: str = "",
    kind: str = "message",
    loop: int = 0,
    created_at: str | None = None,
    batch_id: str | None = None,
    letter_id: str | None = None,
    full_text: str | None = None,
    commit: bool = True,
    written_paths: list[Path] | None = None,
) -> dict:
    """把已渲染的每一页落盘为 .bin 并写入 messages 表。"""
    if not rendered:
        raise RenderError("信里还没有字呢，写一句再寄出吧。")
    clean_title = normalize_title(title)
    created_at = created_at or utc_now()
    batch_id = batch_id or ("bat_" + secrets.token_hex(8))
    letter_id = letter_id or batch_id
    page_count = len(rendered)
    message_ids = ["msg_" + secrets.token_hex(8) for _ in rendered]
    images_dir = Path(images_dir)
    images_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    try:
        for message_id, (frame, _page_text) in zip(message_ids, rendered):
            bin_path = images_dir / f"{message_id}.bin"
            tmp_path = images_dir / f".{message_id}.bin.tmp"
            tmp_path.write_bytes(frame)
            os.replace(tmp_path, bin_path)
            written.append(bin_path)
            if written_paths is not None:
                written_paths.append(bin_path)
        for page_no, (message_id, (_frame, page_text)) in enumerate(
            zip(message_ids, rendered), 1
        ):
            db.execute(
                """
                INSERT INTO messages
                    (id, device_id, invite_token, from_label, text, status, created_at,
                     shown_at, acked_at, kind, title, page_no, page_count, loop,
                     batch_id, letter_id)
                VALUES (?, ?, ?, ?, ?, 'pending', ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    message_id,
                    device_id,
                    invite_token,
                    label,
                    page_text,
                    created_at,
                    kind,
                    clean_title,
                    page_no,
                    page_count,
                    int(bool(loop)),
                    batch_id,
                    letter_id,
                ),
            )
        if int(bool(loop)) == 0:
            queue_state.assign_page_seqs(
                db,
                device_id,
                [
                    (message_id, page_no)
                    for page_no, message_id in enumerate(message_ids, 1)
                ],
            )
            letter_full_text = full_text
            if letter_full_text is None:
                if len(rendered) == 1:
                    letter_full_text = rendered[0][1]
                else:
                    letter_full_text = "\n\n".join(
                        page_text for _frame, page_text in rendered
                    )
            queue_state.register_letter(
                db,
                device_id=device_id,
                letter_id=letter_id,
                full_text=letter_full_text,
                created_at=created_at,
                max_letters=queue_state.MAX_QUEUE_LETTERS,
            )
        if commit:
            db.commit()
    except OSError:
        if commit:
            db.rollback()
        for path in written:
            path.unlink(missing_ok=True)
        raise
    except sqlite3.Error:
        if commit:
            db.rollback()
        if written_paths is None:
            for path in written:
                path.unlink(missing_ok=True)
        raise
    return {
        "message_ids": message_ids,
        "page_count": page_count,
        "batch_id": batch_id,
        "letter_id": letter_id,
        "created_at": created_at,
        "image_bytes": len(rendered[0][0]),
    }


def enqueue_message_pages(
    db: sqlite3.Connection,
    images_dir: Path,
    *,
    device_id: str,
    invite_token: str | None,
    text: str,
    label: str,
    title: str = "",
    kind: str = "message",
    loop: int = 0,
) -> dict:
    cleaned = validate_long_text(text)
    rendered = render_text_pages(cleaned, label, title)
    return store_rendered_pages(
        db,
        images_dir,
        device_id=device_id,
        invite_token=invite_token,
        rendered=rendered,
        label=label,
        title=title,
        kind=kind,
        loop=loop,
        full_text=cleaned,
        commit=True,
    )


def list_devices(data_dir: Path) -> list[dict]:
    init_db(data_dir)
    conn = _connect(data_dir / "love.sqlite3")
    try:
        devices = []
        for row in conn.execute("SELECT id, token, name, created_at FROM devices ORDER BY created_at, id"):
            invites = [
                {
                    "token": inv["token"],
                    "label": inv["label"],
                    "revoked": bool(inv["revoked"]),
                }
                for inv in conn.execute(
                    "SELECT token, label, revoked FROM invites WHERE device_id = ? ORDER BY created_at",
                    (row["id"],),
                )
            ]
            devices.append(
                {
                    "id": row["id"],
                    "token": row["token"],
                    "name": row["name"],
                    "created_at": row["created_at"],
                    "invites": invites,
                }
            )
        return devices
    finally:
        conn.close()


def find_sensitive_word(text: str) -> str | None:
    lowered = text.lower()
    for word in SENSITIVE_WORDS:
        if word.lower() in lowered:
            return word
    if URL_RE.search(text):
        return "链接"
    return None


def create_app(
    data_dir: str | Path | None = None,
    seed: bool = True,
    *,
    oss_env_file: str | Path | None = None,
) -> Flask:
    directory = data_dir_from_env_or_arg(data_dir)
    init_db(directory)

    app = Flask(__name__, template_folder=str(BASE_DIR / "templates"))
    app.config.update(
        DATA_DIR=directory,
        DB_PATH=directory / "love.sqlite3",
        IMAGES_DIR=directory / "images",
        MAX_CONTENT_LENGTH=256 * 1024,
        SEED_INFO=None,
        OSS_ENV_FILE=oss_env_file,
    )
    if seed:
        app.config["SEED_INFO"] = seed_demo_if_empty(directory)

    def get_db() -> sqlite3.Connection:
        conn = g.get("_love_db")
        if conn is None:
            conn = _connect(current_app.config["DB_PATH"])
            g._love_db = conn
        return conn

    @app.teardown_appcontext
    def close_db(_exc: BaseException | None) -> None:
        conn = g.pop("_love_db", None)
        if conn is not None:
            conn.close()

    def lookup_invite(token: str) -> sqlite3.Row | None:
        return get_db().execute(
            """
            SELECT i.token, i.device_id, i.label, i.revoked, d.name AS device_name
            FROM invites i JOIN devices d ON d.id = i.device_id
            WHERE i.token = ? AND i.revoked = 0
            """,
            (token,),
        ).fetchone()

    def authenticate_device(device_id: str):
        header = request.headers.get("Authorization", "")
        if not header.lower().startswith("bearer "):
            return None, (jsonify(error="需要设备令牌（Authorization: Bearer <token>）。"), 401)
        token = header[7:].strip()
        row = get_db().execute(
            "SELECT id, token, name FROM devices WHERE id = ?", (device_id,)
        ).fetchone()
        if row is None or not token or not hmac.compare_digest(row["token"], token):
            return None, (jsonify(error="设备令牌无效。"), 401)
        return row, None

    def no_store(response):
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    def index():
        return render_template_string(LANDING_HTML)

    @app.get("/healthz")
    def healthz():
        return jsonify(ok=True, frame_bytes=FRAME_BYTES)

    @app.get("/api/v1/capabilities")
    def capabilities():
        response = jsonify(
            one_page_max_chars=ONE_PAGE_MAX_CHARS,
            letter_max_chars=ONE_PAGE_MAX_CHARS,
            max_text_chars=MAX_LONG_TEXT_CHARS,
            max_title_chars=MAX_TITLE_CHARS,
            letter_base_font_size=LETTER_BASE_FONT_SIZE,
            letter_min_font_size=LETTER_MIN_FONT_SIZE,
            letter_max_font_size=LETTER_MAX_FONT_SIZE,
            frame_bytes=FRAME_BYTES,
        )
        return no_store(response)

    @app.get("/send/<invite_token>")
    def send_page(invite_token: str):
        invite = lookup_invite(invite_token)
        if invite is None:
            return (
                render_template(
                    "send.html",
                    valid=False,
                    error="这个投信链接不存在，或者已经失效了。请向收信人确认新的链接。",
                    invite_token=invite_token,
                    invite_label="宝贝",
                    device_name="TA",
                    one_page_max_chars=ONE_PAGE_MAX_CHARS,
                    max_title_chars=MAX_TITLE_CHARS,
                ),
                404,
            )
        return render_template(
            "send.html",
            valid=True,
            error=None,
            invite_token=invite_token,
            invite_label=invite["label"] or "宝贝",
            device_name=invite["device_name"] or "TA",
            one_page_max_chars=ONE_PAGE_MAX_CHARS,
            max_title_chars=MAX_TITLE_CHARS,
        )

    @app.post("/api/v1/invites/<invite_token>/messages")
    def create_message(invite_token: str):
        invite = lookup_invite(invite_token)
        if invite is None:
            return jsonify(error="这个投信链接不存在，或者已经失效了。"), 404

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            payload = request.form.to_dict(flat=True)

        try:
            text = validate_long_text(payload.get("text", ""))
            if len(text) > ONE_PAGE_MAX_CHARS:
                raise RenderError(
                    f"一页最多约 {ONE_PAGE_MAX_CHARS} 字，"
                    f"请精简到 {ONE_PAGE_MAX_CHARS} 字以内再寄出。"
                )
            label_raw = payload.get("from_label")
            if label_raw is not None and not isinstance(label_raw, str):
                raise RenderError("来源标签格式不太对。")
            label_clean = " ".join((label_raw or "").replace("\u3000", " ").split())
            if len(label_clean) > MAX_LABEL_CHARS:
                raise RenderError(f"来源标签最多 {MAX_LABEL_CHARS} 个字。")
            label = label_clean or invite["label"] or "宝贝"

            title = normalize_title(payload.get("title"))
            kind_raw = payload.get("kind")
            if kind_raw is None:
                kind = "message"
            elif not isinstance(kind_raw, str):
                raise RenderError("消息类型格式不太对。")
            else:
                kind = kind_raw.strip().lower() or "message"
                if kind not in VALID_MESSAGE_KINDS:
                    raise RenderError("消息类型只支持 message、note、daughter。")

            blocked = find_sensitive_word(text)
            if not blocked and title:
                blocked = find_sensitive_word(title)
            if blocked:
                raise RenderError("这句话里有些词不太适合寄出，换一种温暖的说法吧。")
        except RenderError as exc:
            return jsonify(error=str(exc)), 400

        db = get_db()
        images_dir: Path = current_app.config["IMAGES_DIR"]
        try:
            result = enqueue_message_pages(
                db,
                images_dir,
                device_id=invite["device_id"],
                invite_token=invite_token,
                text=text,
                label=label,
                title=title,
                kind=kind,
                loop=0,
            )
        except RenderError as exc:
            return jsonify(error=str(exc)), 400
        except FontError as exc:
            return jsonify(error=f"服务器字体配置有问题：{exc}"), 500
        except OSError as exc:
            return jsonify(error=f"保存点阵文件失败：{exc}"), 500
        except sqlite3.Error as exc:
            return jsonify(error=f"保存消息失败：{exc}"), 500

        message_id = result["message_ids"][0]
        response = jsonify(
            ok=True,
            message_id=message_id,
            message_ids=result["message_ids"],
            page_count=result["page_count"],
            batch_id=result["batch_id"],
            letter_id=result["letter_id"],
            device_id=invite["device_id"],
            from_label=label,
            title=title,
            kind=kind,
            page_no=1,
            text=text,
            image_url=f"/api/v1/images/{message_id}.bin",
            image_bytes=result["image_bytes"],
            created_at=result["created_at"],
        )
        response.status_code = 201
        return no_store(response)

    def _admin_guard():
        addr = (request.remote_addr or "").strip()
        allowed = ("127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost")
        if addr and addr not in allowed:
            return jsonify(error="管理 API 仅允许本机回环访问。"), 403
        return None

    @app.get("/api/v1/admin/devices/<device_id>/queue")
    def admin_get_queue(device_id: str):
        guard = _admin_guard()
        if guard is not None:
            return guard
        try:
            payload = admin_queue.get_queue(
                Path(current_app.config["DATA_DIR"]),
                device_id,
                max_letters=queue_state.MAX_QUEUE_LETTERS,
            )
        except admin_queue.AdminError as exc:
            return jsonify(error=exc.message), exc.status
        except Exception as exc:
            current_app.logger.exception("读取管理队列失败")
            return jsonify(error=f"读取队列失败：{exc}"), 500
        return no_store(jsonify(payload))

    @app.patch("/api/v1/admin/devices/<device_id>/queue/<letter_id>")
    def admin_patch_queue_letter(device_id: str, letter_id: str):
        guard = _admin_guard()
        if guard is not None:
            return guard
        if not DEVICE_ID_RE.match(device_id):
            return jsonify(error="设备不存在。"), 404
        payload = request.get_json(silent=True)
        try:
            result = admin_queue.edit_letter(
                Path(current_app.config["DATA_DIR"]),
                device_id,
                letter_id,
                payload,
                env_file=current_app.config.get("OSS_ENV_FILE"),
                max_letters=queue_state.MAX_QUEUE_LETTERS,
                logger=current_app.logger,
            )
        except admin_queue.AdminError as exc:
            return jsonify(error=exc.message), exc.status
        except TimeoutError as exc:
            return jsonify(error=str(exc)), 503
        except Exception as exc:
            current_app.logger.exception("编辑队列信件失败")
            return jsonify(error=f"编辑失败：{exc}"), 500
        return no_store(jsonify(result))

    @app.delete("/api/v1/admin/devices/<device_id>/queue/<letter_id>")
    def admin_delete_queue_letter(device_id: str, letter_id: str):
        guard = _admin_guard()
        if guard is not None:
            return guard
        if not DEVICE_ID_RE.match(device_id):
            return jsonify(error="设备不存在。"), 404
        try:
            result = admin_queue.delete_letter(
                Path(current_app.config["DATA_DIR"]),
                device_id,
                letter_id,
                env_file=current_app.config.get("OSS_ENV_FILE"),
                max_letters=queue_state.MAX_QUEUE_LETTERS,
                logger=current_app.logger,
            )
        except admin_queue.AdminError as exc:
            return jsonify(error=exc.message), exc.status
        except TimeoutError as exc:
            return jsonify(error=str(exc)), 503
        except Exception as exc:
            current_app.logger.exception("删除队列信件失败")
            return jsonify(error=f"删除失败：{exc}"), 500
        return no_store(jsonify(result))

    @app.get("/api/v1/devices/<device_id>/next")
    def next_message(device_id: str):
        device, error = authenticate_device(device_id)
        if error is not None:
            return error
        if os.environ.get("LOVE_OSS_SYNC_ON_NEXT", "1").strip().lower() not in (
            "0",
            "false",
            "no",
            "off",
        ):
            try:
                from oss_inbox import sync_device_inbox_if_configured

                oss_summary = sync_device_inbox_if_configured(
                    Path(current_app.config["DATA_DIR"]),
                    device["id"],
                    logger=current_app.logger,
                )
                if oss_summary and oss_summary.get("imported"):
                    current_app.logger.info(
                        "OSS inbox 已导入 %s 条 / %s 页",
                        oss_summary.get("imported"),
                        oss_summary.get("pages"),
                    )
            except Exception as exc:
                current_app.logger.warning(
                    "OSS inbox 同步失败（不影响 /next）：%s", exc
                )
        db = get_db()
        next_sql = """
            SELECT id, from_label, text, created_at, kind, title,
                   page_no, page_count, loop
            FROM messages
            WHERE device_id = ? AND status = 'pending' AND loop = ?
            ORDER BY created_at ASC, rowid ASC
            LIMIT 1
            """
        # 优先显示 loop=0 的普通/note/OSS 来信；没有普通 pending 时才轮到 loop=1 的女儿信。
        row = db.execute(next_sql, (device["id"], 0)).fetchone()
        if row is None:
            row = db.execute(next_sql, (device["id"], 1)).fetchone()
        if row is None:
            # 循环队列：没有 pending 时，把本设备所有 loop=1 且已 ack 的消息
            # 重置为 pending（清空 ack），让女儿的信读完自动回到第一封。
            try:
                cursor = db.execute(
                    """
                    UPDATE messages
                    SET status = 'pending', shown_at = NULL, acked_at = NULL
                    WHERE device_id = ? AND loop = 1 AND status = 'acked'
                    """,
                    (device["id"],),
                )
                db.commit()
            except sqlite3.Error as exc:
                db.rollback()
                return jsonify(error=f"读取消息失败：{exc}"), 500
            if cursor.rowcount:
                row = db.execute(next_sql, (device["id"], 1)).fetchone()
        if row is None:
            return "", 204, {"Cache-Control": "no-store"}

        response = jsonify(
            message_id=row["id"],
            kind=row["kind"] or "message",
            from_label=row["from_label"],
            title=row["title"] or "",
            page_no=row["page_no"] or 1,
            page_count=row["page_count"] or 1,
            loop=bool(row["loop"]),
            text=row["text"],
            created_at=row["created_at"],
            image_url=f"/api/v1/images/{row['id']}.bin",
            image_bytes=FRAME_BYTES,
            display={"mode": "image", "ttl_seconds": 3600},
        )
        return no_store(response)

    @app.get("/api/v1/images/<message_id>.bin")
    def message_image(message_id: str):
        row = get_db().execute(
            """
            SELECT m.id, m.device_id, d.token
            FROM messages m JOIN devices d ON d.id = m.device_id
            WHERE m.id = ?
            """,
            (message_id,),
        ).fetchone()
        if row is None:
            return jsonify(error="消息不存在。"), 404
        header = request.headers.get("Authorization", "")
        if not header.lower().startswith("bearer "):
            return jsonify(error="需要设备令牌（Authorization: Bearer <token>）。"), 401
        token = header[7:].strip()
        if not token or not hmac.compare_digest(row["token"], token):
            return jsonify(error="设备令牌无效。"), 401
        bin_path: Path = current_app.config["IMAGES_DIR"] / f"{message_id}.bin"
        if not bin_path.is_file():
            return jsonify(error="点阵文件不存在，请重新发信。"), 404
        response = send_file(
            str(bin_path),
            mimetype="application/octet-stream",
            as_attachment=False,
            download_name=f"{message_id}.bin",
            max_age=0,
        )
        return no_store(response)

    @app.post("/api/v1/devices/<device_id>/messages/<message_id>/ack")
    def ack_message(device_id: str, message_id: str):
        device, error = authenticate_device(device_id)
        if error is not None:
            return error
        db = get_db()
        row = db.execute(
            "SELECT id, status, shown_at FROM messages WHERE id = ? AND device_id = ?",
            (message_id, device["id"]),
        ).fetchone()
        if row is None:
            return jsonify(error="没有找到这条消息。"), 404

        if row["status"] != "acked":
            payload = request.get_json(silent=True) or {}
            if not isinstance(payload, dict):
                payload = {}
            now = utc_now()
            shown_at = payload.get("shown_at")
            if not isinstance(shown_at, str) or not shown_at.strip() or len(shown_at) > 64:
                shown_at = now
            shown_seconds = payload.get("shown_seconds")
            if isinstance(shown_seconds, bool) or not isinstance(shown_seconds, (int, float)):
                shown_seconds = None
            try:
                db.execute(
                    """
                    UPDATE messages
                    SET status = 'acked', shown_at = ?, acked_at = ?
                    WHERE id = ? AND device_id = ?
                    """,
                    (shown_at.strip(), now, message_id, device["id"]),
                )
                db.commit()
            except sqlite3.Error as exc:
                db.rollback()
                return jsonify(error=f"确认失败：{exc}"), 500
            response = jsonify(
                ok=True,
                message_id=message_id,
                status="acked",
                shown_at=shown_at.strip(),
                shown_seconds=shown_seconds,
                acked_at=now,
            )
            return no_store(response)

        response = jsonify(
            ok=True,
            message_id=message_id,
            status="acked",
            shown_at=row["shown_at"],
            already_acked=True,
        )
        return no_store(response)

    return app


def print_seed_info(info: dict | None, data_dir: Path, base_url: str) -> None:
    print("=" * 64)
    print("来自爱的信 · K8902 本地 MVP 服务")
    print(f"  数据目录: {data_dir}")
    if info:
        print("  已自动创建示例设备与投信链接（仅本地演示，请勿用于生产）：")
        print(f"    device_id:    {info['device_id']}")
        print(f"    device_token: {info['device_token']}")
        print(f"    invite_token: {info['invite_token']}")
        print(f"    投信页面:     {base_url}/send/{info['invite_token']}")
        print(f"    固件 config:  BASE_URL = \"{base_url}\"")
    else:
        print("  数据库里已有设备；可用 `python3 app.py --list` 查看本地调试信息。")
    print("  说明：本地 MVP，不含生产级鉴权、多用户与漂流瓶审核后台。")
    print("=" * 64)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="来自爱的信 · K8902 本地 MVP 服务端")
    parser.add_argument("--host", default=os.environ.get("LOVE_HOST", "127.0.0.1"))
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("LOVE_PORT", "5002")),
        help="监听端口（默认 5002；本机管理 API 建议 127.0.0.1:5002）",
    )
    parser.add_argument("--data-dir", default=os.environ.get("LOVE_DATA_DIR"))
    parser.add_argument(
        "--env-file",
        default=None,
        help="指定 OSS env 文件（如 ~/.config/flash/oss.env；也可用 LOVE_OSS_ENV_FILE）",
    )
    parser.add_argument("--list", action="store_true", help="列出本地设备与投信链接（含 token，仅本地调试）")
    parser.add_argument("--create-device", metavar="DEVICE_ID", help="手工创建设备，例如 IMEI")
    parser.add_argument("--name", default="", help="配合 --create-device 的设备名称")
    parser.add_argument("--label", default="宝贝", help="配合 --create-device 的默认来源标签")
    args = parser.parse_args(argv)

    data_dir = data_dir_from_env_or_arg(args.data_dir)
    base_url = public_base_url(args.host, args.port)

    if args.list:
        devices = list_devices(data_dir)
        if not devices:
            print("还没有设备；先运行 `python3 app.py` 自动生成示例设备。")
            return 0
        print("本地调试信息（含设备 token，请勿公开）：")
        for device in devices:
            print(f"- device_id: {device['id']}  name: {device['name'] or '-'}")
            print(f"  device_token: {device['token']}")
            for invite in device["invites"]:
                state = "已作废" if invite["revoked"] else "可用"
                print(
                    f"  invite[{state}] label={invite['label']}: "
                    f"{base_url}/send/{invite['token']}"
                )
        return 0

    if args.create_device:
        try:
            info = create_device(data_dir, args.create_device, args.name, args.label)
        except ValueError as exc:
            print(f"创建失败：{exc}", file=sys.stderr)
            return 1
        print("已创建设备与投信链接（请妥善保存，仅本地调试显示）：")
        print(f"  device_id:    {info['device_id']}")
        print(f"  device_token: {info['device_token']}")
        print(f"  invite_token: {info['invite_token']}")
        print(f"  投信页面:     {base_url}/send/{info['invite_token']}")
        return 0

    app = create_app(data_dir, oss_env_file=args.env_file)
    print_seed_info(app.config.get("SEED_INFO"), data_dir, base_url)
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print(
            "提示：管理 API 仅接受本机回环请求；如需 Flash Web 代理调用，"
            "建议只用 --host 127.0.0.1 --port 5002 启动本机管理服务。",
            file=sys.stderr,
        )
    debug = os.environ.get("LOVE_DEBUG", "").strip().lower() in ("1", "true", "yes")
    app.run(host=args.host, port=args.port, debug=debug, threaded=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
