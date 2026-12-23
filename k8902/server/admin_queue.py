#!/usr/bin/env python3
"""本地管理 API 的环形队列操作：查看 / 编辑 / 删除一封新信。

只在本机回环使用，不暴露公网、无需 CORS。所有写操作都在 ``publish_lock``
保护下完成（DB 持久状态 + 立即重写 OSS manifest），保证与常驻 daemon 并发时
不会用旧 manifest 覆盖刚完成的管理操作。
"""
from __future__ import annotations

import logging
import os
import secrets
import sqlite3
from pathlib import Path

import oss_inbox
from queue_state import (
    MAX_QUEUE_LETTERS,
    STATE_ACTIVE,
    STATE_DELETED,
    assign_page_seqs,
    build_letter_view,
    build_queue_view,
    get_queue_entry,
    letter_pages,
    page_seq_map,
    reconstruct_letter_text,
)
from render import (
    FontError,
    MAX_LABEL_CHARS,
    ONE_PAGE_MAX_CHARS,
    RenderError,
    normalize_text,
    normalize_title,
    render_pages,
)

LOGGER = logging.getLogger("love.admin")

MESSAGE_COLUMNS = (
    "id",
    "device_id",
    "invite_token",
    "from_label",
    "text",
    "status",
    "created_at",
    "shown_at",
    "acked_at",
    "kind",
    "title",
    "page_no",
    "page_count",
    "loop",
    "batch_id",
    "letter_id",
)


class AdminError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _connect(data_dir: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(data_dir / "love.sqlite3"), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _require_device(conn: sqlite3.Connection, device_id: str) -> None:
    row = conn.execute("SELECT 1 FROM devices WHERE id = ?", (device_id,)).fetchone()
    if row is None:
        raise AdminError("设备不存在。", 404)


def _require_active_letter(
    conn: sqlite3.Connection, device_id: str, letter_id: str
) -> tuple[sqlite3.Row, list[sqlite3.Row]]:
    _require_device(conn, device_id)
    entry = get_queue_entry(conn, device_id, letter_id)
    if entry is None or entry["state"] != STATE_ACTIVE:
        raise AdminError("队列里没有这封信，可能已删除或已被挤出队列。", 404)
    pages = letter_pages(conn, device_id, letter_id)
    if not pages:
        raise AdminError("队列里的这封信没有可显示的页面。", 404)
    return entry, pages


def load_admin_oss_config(env_file: str | Path | None = None) -> dict:
    try:
        config = oss_inbox.load_config(env_file=env_file)
    except Exception as exc:  # pragma: no cover - 配置读取异常兜底
        raise AdminError(f"读取 OSS 配置失败：{exc}", 503) from exc
    if not config.get("configured"):
        missing = "、".join(config.get("missing", [])) or "缺少必要配置"
        raise AdminError(
            "OSS 未配置：缺少 "
            + missing
            + "。请设置 LOVE_OSS_* / FLASH_OSS_* 环境变量或 "
            "~/.config/flash/oss.env（也可启动时用 --env-file 指定）。",
            503,
        )
    return config


def _validate_patch_payload(payload: object) -> dict:
    if not isinstance(payload, dict):
        raise AdminError("请求体应为 JSON 对象。", 400)
    updates: dict = {}
    if "text" in payload:
        raw_text = payload["text"]
        if not isinstance(raw_text, str):
            raise AdminError("正文格式不太对。", 400)
        cleaned = normalize_text(raw_text)
        if not cleaned or len(cleaned) > ONE_PAGE_MAX_CHARS:
            # 空正文与超过一页上限都返回统一、清晰的中文提示。
            raise AdminError("一页最多 150 字，请精简后再保存", 400)
        updates["text"] = cleaned
    if "title" in payload:
        raw_title = payload["title"]
        if raw_title is not None and not isinstance(raw_title, str):
            raise AdminError("标题格式不太对。", 400)
        try:
            updates["title"] = normalize_title(raw_title or "")
        except RenderError as exc:
            raise AdminError(str(exc), 400) from exc
    if "from_label" in payload:
        raw_label = payload["from_label"]
        if not isinstance(raw_label, str):
            raise AdminError("落款格式不太对。", 400)
        label = " ".join(raw_label.replace("\u3000", " ").split())
        label = "".join(ch for ch in label if ch.isprintable())
        if not label:
            raise AdminError("落款不能为空。", 400)
        if len(label) > MAX_LABEL_CHARS:
            raise AdminError(f"落款最多 {MAX_LABEL_CHARS} 个字。", 400)
        updates["from_label"] = label
    if not updates:
        raise AdminError("至少需要提供 title、from_label、text 中的一个字段。", 400)
    return updates


def get_queue(
    data_dir: str | Path,
    device_id: str,
    *,
    max_letters: int = MAX_QUEUE_LETTERS,
) -> dict:
    directory = Path(data_dir).expanduser().resolve()
    conn = _connect(directory)
    try:
        _require_device(conn, device_id)
        queue = build_queue_view(conn, device_id, max_letters=max_letters)
        return {
            "device_id": device_id,
            "max_letters": max_letters,
            "generated_at": _utc_now(),
            "queue": queue,
        }
    finally:
        conn.close()


def _snapshot_pages(pages: list[sqlite3.Row]) -> list[dict]:
    return [dict(row) for row in pages]


def _snapshot_files(images_dir: Path, pages: list[sqlite3.Row]) -> dict[str, bytes | None]:
    snapshots: dict[str, bytes | None] = {}
    for row in pages:
        path = images_dir / f"{row['id']}.bin"
        try:
            snapshots[row["id"]] = path.read_bytes() if path.is_file() else None
        except OSError:
            snapshots[row["id"]] = None
    return snapshots


def _restore_files(images_dir: Path, snapshots: dict[str, bytes | None]) -> None:
    for message_id, data in snapshots.items():
        path = images_dir / f"{message_id}.bin"
        try:
            if data is None:
                path.unlink(missing_ok=True)
            else:
                tmp = images_dir / f".{message_id}.bin.tmp"
                tmp.write_bytes(data)
                os.replace(tmp, path)
        except OSError:
            pass


def _write_frame(images_dir: Path, message_id: str, frame: bytes) -> None:
    images_dir.mkdir(parents=True, exist_ok=True)
    tmp = images_dir / f".{message_id}.bin.tmp"
    tmp.write_bytes(frame)
    os.replace(tmp, images_dir / f"{message_id}.bin")


def _restore_messages(
    directory: Path,
    device_id: str,
    letter_id: str,
    old_pages: list[dict],
    old_queue: dict,
    images_dir: Path,
    file_snapshots: dict[str, bytes | None],
    *,
    current_page_ids: list[str],
) -> None:
    """发布失败时回滚编辑/删除：恢复 messages、inbox_queue 与本地点阵。"""
    conn = _connect(directory)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "DELETE FROM messages WHERE device_id = ? AND letter_id = ?",
            (device_id, letter_id),
        )
        placeholders = ",".join("?" for _ in MESSAGE_COLUMNS)
        columns = ",".join(MESSAGE_COLUMNS)
        for row in old_pages:
            conn.execute(
                f"INSERT OR REPLACE INTO messages ({columns}) VALUES ({placeholders})",
                tuple(row.get(col) for col in MESSAGE_COLUMNS),
            )
        conn.execute(
            """
            UPDATE inbox_queue
            SET state = ?, position = ?, text = ?, added_at = ?, updated_at = ?
            WHERE device_id = ? AND letter_id = ?
            """,
            (
                old_queue["state"],
                old_queue["position"],
                old_queue["text"],
                old_queue["added_at"],
                old_queue["updated_at"],
                device_id,
                letter_id,
            ),
        )
        conn.commit()
    except sqlite3.Error:
        conn.rollback()
        raise
    finally:
        conn.close()
    snapshots = dict(file_snapshots)
    for message_id in current_page_ids:
        if message_id not in snapshots:
            snapshots[message_id] = None
    _restore_files(images_dir, snapshots)


def _delete_outbox_pages(
    config: dict,
    device_id: str,
    message_ids: list[str],
    logger: logging.Logger,
) -> None:
    for message_id in message_ids:
        try:
            key = oss_inbox.outbox_page_key(config, device_id, message_id)
            oss_inbox.oss_delete_object(config, key)
        except Exception as exc:
            logger.warning("清理 outbox 页面失败（可忽略，manifest 已不再引用）：%s", exc)


def _letter_response(
    directory: Path,
    device_id: str,
    letter_id: str,
    max_letters: int,
) -> tuple[dict, list[dict]]:
    conn = _connect(directory)
    try:
        seq_map = page_seq_map(conn, device_id)
        entry = get_queue_entry(conn, device_id, letter_id)
        if entry is None:
            raise AdminError("队列里没有这封信。", 404)
        letter = build_letter_view(conn, device_id, entry, seq_map)
        if letter is None:
            raise AdminError("队列里的这封信没有可显示的页面。", 404)
        queue = build_queue_view(conn, device_id, max_letters=max_letters)
        return letter, queue
    finally:
        conn.close()


def edit_letter(
    data_dir: str | Path,
    device_id: str,
    letter_id: str,
    payload: object,
    *,
    env_file: str | Path | None = None,
    max_letters: int = MAX_QUEUE_LETTERS,
    logger: logging.Logger | None = None,
) -> dict:
    log = logger or LOGGER
    updates = _validate_patch_payload(payload)
    directory = Path(data_dir).expanduser().resolve()
    images_dir = directory / "images"

    # 先确认目标存在（404），再检查 OSS 配置（503），避免未配置时误报不存在。
    conn = _connect(directory)
    try:
        _require_active_letter(conn, device_id, letter_id)
    finally:
        conn.close()
    config = load_admin_oss_config(env_file)

    from publish_lock import publish_lock
    from publish_oss import publish_device

    with publish_lock(directory):
        conn = _connect(directory)
        try:
            entry, old_pages = _require_active_letter(conn, device_id, letter_id)
            old_title = old_pages[0]["title"] or ""
            old_label = old_pages[0]["from_label"] or "宝贝"
            old_text = entry["text"] or reconstruct_letter_text(old_pages)
            new_title = updates.get("title", old_title)
            new_label = updates.get("from_label", old_label)
            new_text = updates.get("text", old_text)

            try:
                rendered = render_pages(new_text, new_label, new_title)
            except RenderError as exc:
                raise AdminError(str(exc), 400) from exc
            except FontError as exc:
                raise AdminError(f"服务器字体配置有问题：{exc}", 500) from exc
            if "text" in updates and len(rendered) != 1:
                raise AdminError("一页最多 150 字，请精简后再保存", 400)
            if not rendered:
                raise AdminError("信里还没有字呢，写一句再保存吧。", 400)

            old_rows = _snapshot_pages(old_pages)
            old_queue = dict(entry)
            file_snapshots = _snapshot_files(images_dir, old_pages)
        finally:
            conn.close()

        new_count = len(rendered)
        page_ids: list[str] = []
        new_page_ids: list[str] = []
        if new_count <= len(old_pages):
            page_ids = [row["id"] for row in old_pages[:new_count]]
            extra_old_pages = old_pages[new_count:]
        else:
            page_ids = [row["id"] for row in old_pages]
            while len(page_ids) < new_count:
                new_id = "msg_" + secrets.token_hex(8)
                page_ids.append(new_id)
                new_page_ids.append(new_id)
            extra_old_pages = []

        # 先写本地点阵文件，保留旧内容快照以便发布失败回滚。
        try:
            for message_id, page in zip(page_ids, rendered):
                _write_frame(images_dir, message_id, page.frame)
        except OSError as exc:
            _restore_files(images_dir, file_snapshots)
            raise AdminError(f"保存点阵文件失败：{exc}", 500) from exc

        now = _utc_now()
        old_first = old_rows[0]
        batch_id = old_first.get("batch_id") or letter_id
        conn = _connect(directory)
        try:
            for page_no, (message_id, page) in enumerate(zip(page_ids, rendered), 1):
                if page_no <= len(old_pages):
                    conn.execute(
                        """
                        UPDATE messages
                        SET from_label = ?, text = ?, title = ?, page_no = ?,
                            page_count = ?, letter_id = ?, batch_id = ?
                        WHERE id = ? AND device_id = ?
                        """,
                        (
                            new_label,
                            page.text,
                            new_title,
                            page_no,
                            new_count,
                            letter_id,
                            batch_id,
                            message_id,
                            device_id,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO messages
                            (id, device_id, invite_token, from_label, text, status,
                             created_at, shown_at, acked_at, kind, title, page_no,
                             page_count, loop, batch_id, letter_id)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                        """,
                        (
                            message_id,
                            device_id,
                            old_first.get("invite_token"),
                            new_label,
                            page.text,
                            old_first.get("status") or "pending",
                            old_first.get("created_at") or now,
                            old_first.get("shown_at"),
                            old_first.get("acked_at"),
                            old_first.get("kind") or "note",
                            new_title,
                            page_no,
                            new_count,
                            batch_id,
                            letter_id,
                        ),
                    )
            for row in extra_old_pages:
                conn.execute(
                    "DELETE FROM messages WHERE id = ? AND device_id = ?",
                    (row["id"], device_id),
                )
            conn.execute(
                "UPDATE inbox_queue SET text = ?, updated_at = ? "
                "WHERE device_id = ? AND letter_id = ?",
                (new_text, now, device_id, letter_id),
            )
            assign_page_seqs(
                conn,
                device_id,
                [(message_id, page_no) for page_no, message_id in enumerate(page_ids, 1)],
            )
            conn.commit()
        except (sqlite3.Error, OSError) as exc:
            conn.rollback()
            conn.close()
            restore_snapshots = dict(file_snapshots)
            for message_id in new_page_ids:
                restore_snapshots[message_id] = None
            _restore_files(images_dir, restore_snapshots)
            raise AdminError(f"更新数据库失败：{exc}", 500) from exc
        finally:
            try:
                conn.close()
            except Exception:
                pass

        try:
            publish_device(
                directory,
                device_id,
                config=config,
                max_letters=max_letters,
                logger=log,
                acquire_lock=False,
            )
        except Exception as exc:
            try:
                _restore_messages(
                    directory,
                    device_id,
                    letter_id,
                    old_rows,
                    old_queue,
                    images_dir,
                    file_snapshots,
                    current_page_ids=page_ids,
                )
            except Exception as restore_exc:  # pragma: no cover - 回滚失败仅告警
                log.error("回滚编辑失败：%s", restore_exc)
            raise AdminError(f"发布 OSS 失败：{exc}", 502) from exc

        # 发布成功后再清理被合并掉的多余页面（本地 + OSS 对象，best effort）。
        extra_ids = [row["id"] for row in extra_old_pages]
        for message_id in extra_ids:
            (images_dir / f"{message_id}.bin").unlink(missing_ok=True)
        if extra_ids:
            _delete_outbox_pages(config, device_id, extra_ids, log)

    letter, queue = _letter_response(directory, device_id, letter_id, max_letters)
    return {"ok": True, "letter": letter, "queue": queue}


def delete_letter(
    data_dir: str | Path,
    device_id: str,
    letter_id: str,
    *,
    env_file: str | Path | None = None,
    max_letters: int = MAX_QUEUE_LETTERS,
    logger: logging.Logger | None = None,
) -> dict:
    log = logger or LOGGER
    directory = Path(data_dir).expanduser().resolve()
    images_dir = directory / "images"

    conn = _connect(directory)
    try:
        _require_active_letter(conn, device_id, letter_id)
    finally:
        conn.close()
    config = load_admin_oss_config(env_file)

    from publish_lock import publish_lock
    from publish_oss import publish_device

    with publish_lock(directory):
        conn = _connect(directory)
        try:
            entry, old_pages = _require_active_letter(conn, device_id, letter_id)
            old_rows = _snapshot_pages(old_pages)
            old_queue = dict(entry)
            file_snapshots = _snapshot_files(images_dir, old_pages)
            now = _utc_now()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE inbox_queue SET state = ?, text = '', updated_at = ? "
                    "WHERE device_id = ? AND letter_id = ?",
                    (STATE_DELETED, now, device_id, letter_id),
                )
                # 删除消息页；oss_imports 记录保留（防止同 key 再次 sync 复活），
                # outbox_seq 记录保留（保证 seq 高水位不回退，设备不会把新信误判为旧信）。
                conn.execute(
                    "DELETE FROM messages WHERE device_id = ? AND letter_id = ?",
                    (device_id, letter_id),
                )
                conn.commit()
            except sqlite3.Error as exc:
                conn.rollback()
                raise AdminError(f"删除队列成员失败：{exc}", 500) from exc
        finally:
            conn.close()

        try:
            publish_device(
                directory,
                device_id,
                config=config,
                max_letters=max_letters,
                logger=log,
                acquire_lock=False,
            )
        except Exception as exc:
            try:
                _restore_messages(
                    directory,
                    device_id,
                    letter_id,
                    old_rows,
                    old_queue,
                    images_dir,
                    file_snapshots,
                    current_page_ids=[],
                )
            except Exception as restore_exc:  # pragma: no cover - 回滚失败仅告警
                log.error("回滚删除失败：%s", restore_exc)
            raise AdminError(f"发布 OSS 失败：{exc}", 502) from exc

        removed_ids = [row["id"] for row in old_pages]
        for message_id in removed_ids:
            (images_dir / f"{message_id}.bin").unlink(missing_ok=True)
        if removed_ids:
            _delete_outbox_pages(config, device_id, removed_ids, log)

    conn = _connect(directory)
    try:
        queue = build_queue_view(conn, device_id, max_letters=max_letters)
    finally:
        conn.close()
    return {"ok": True, "queue": queue}
