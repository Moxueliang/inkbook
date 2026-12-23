#!/usr/bin/env python3
"""环形队列（最近 MAX_QUEUE_LETTERS 封新信）的持久化状态与迁移。

设计：
- ``messages.letter_id``：一封新信的稳定标识（新信直接复用 batch_id；
  旧库里 batch_id 为空的历史消息按 created_at/title/from_label/page_count 等
  可恢复字段分组回填，绝不要求重新导入）。
- ``inbox_queue`` 表：记录每封信在环形队列里的状态（active / evicted / deleted）、
  入队顺序 position、完整正文 text（便于管理 API 展示完整正文）。
  * 新信入队只追加在队尾；超过上限时最旧的 active 信永久标记为 evicted；
  * 管理 API 删除时标记为 deleted（墓碑），不会从 evicted 历史信里拉一封补位；
  * 编辑只更新消息内容和队列 text，不改 position / state，保持原顺序与 seq；
  * 重复 publish / OSS sync 都是幂等的，不会复活 evicted / deleted 的信。
- ``outbox_seq`` 仍作为设备看到的单调递增 seq 来源；删页/删信后保留历史 seq 行，
  确保后续新信分配到的 seq 始终大于设备已见过的最大 seq，不会被误判为旧信。
"""
from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime, timezone

MAX_QUEUE_LETTERS = 10
STATE_ACTIVE = "active"
STATE_EVICTED = "evicted"
STATE_DELETED = "deleted"
VALID_QUEUE_STATES = (STATE_ACTIVE, STATE_EVICTED, STATE_DELETED)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _as_int(value: object, default: int = 1) -> int:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return number if number >= 1 else default


def backfill_letter_ids(conn: sqlite3.Connection) -> None:
    """为缺少 letter_id 的历史 / 旧版消息回填稳定的 letter_id。"""
    rows = conn.execute(
        """
        SELECT rowid AS _rowid, id, device_id, from_label, text, created_at,
               kind, title, page_no, page_count, loop, batch_id
        FROM messages
        WHERE letter_id IS NULL OR letter_id = ''
        ORDER BY device_id ASC, created_at ASC, rowid ASC
        """
    ).fetchall()
    if not rows:
        return

    empty_batch_rows = []
    for row in rows:
        batch_id = (row["batch_id"] or "").strip()
        if batch_id:
            conn.execute(
                "UPDATE messages SET letter_id = ? "
                "WHERE id = ? AND (letter_id IS NULL OR letter_id = '')",
                (batch_id, row["id"]),
            )
        else:
            empty_batch_rows.append(row)

    if not empty_batch_rows:
        return

    # 兼容更早版本（batch_id 列还没有或为空）：按旧的“同一封信”特征分组。
    groups: dict[tuple, list[sqlite3.Row]] = {}
    for row in empty_batch_rows:
        key = (
            row["device_id"],
            int(row["loop"] or 0),
            row["created_at"] or "",
            row["title"] or "",
            row["from_label"] or "",
            _as_int(row["page_count"], 1),
        )
        groups.setdefault(key, []).append(row)

    for key, items in groups.items():
        page_count = key[5]
        items_sorted = sorted(
            items,
            key=lambda row: (_as_int(row["page_no"], 1), str(row["id"])),
        )
        page_nos = [_as_int(row["page_no"], 1) for row in items_sorted]
        if len(items_sorted) == page_count and page_nos == list(range(1, page_count + 1)):
            digest = hashlib.sha1(
                "|".join(str(part) for part in key).encode("utf-8")
            ).hexdigest()[:16]
            base = f"legacy_{digest}"
            letter_id = base
            suffix = 1
            while conn.execute(
                "SELECT 1 FROM messages WHERE device_id = ? AND letter_id = ? LIMIT 1",
                (key[0], letter_id),
            ).fetchone():
                suffix += 1
                letter_id = f"{base}_{suffix}"
            for row in items_sorted:
                conn.execute(
                    "UPDATE messages SET letter_id = ? WHERE id = ?",
                    (letter_id, row["id"]),
                )
        else:
            # 无法可靠分组时退化为一条消息一封信（用消息 id 保持稳定）。
            for row in items_sorted:
                letter_id = f"legacy_{row['id']}"
                conn.execute(
                    "UPDATE messages SET letter_id = ? WHERE id = ?",
                    (letter_id, row["id"]),
                )


def ensure_outbox_seqs(conn: sqlite3.Connection) -> None:
    """为缺少 outbox_seq 的 loop=0 页面补单调递增 seq（兼容旧库迁移）。"""
    devices = [
        row["device_id"]
        for row in conn.execute(
            "SELECT DISTINCT device_id FROM messages WHERE loop = 0"
        )
    ]
    for device_id in devices:
        row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM outbox_seq WHERE device_id = ?",
            (device_id,),
        ).fetchone()
        max_seq = int(row[0] or 0)
        missing = conn.execute(
            """
            SELECT m.id, m.page_no
            FROM messages m
            LEFT JOIN outbox_seq s
              ON s.device_id = m.device_id
             AND s.message_id = m.id
             AND s.page_no = m.page_no
            WHERE m.device_id = ? AND m.loop = 0 AND s.seq IS NULL
            ORDER BY m.created_at ASC, m.rowid ASC, m.page_no ASC
            """,
            (device_id,),
        ).fetchall()
        for item in missing:
            max_seq += 1
            conn.execute(
                "INSERT OR REPLACE INTO outbox_seq "
                "(device_id, message_id, page_no, seq) VALUES (?, ?, ?, ?)",
                (
                    device_id,
                    item["id"],
                    _as_int(item["page_no"], 1),
                    max_seq,
                ),
            )


def reconstruct_letter_text(pages: list[sqlite3.Row]) -> str:
    """从多页消息行尽量还原完整正文；单页直接返回该页正文。"""
    texts = [row["text"] or "" for row in pages]
    if not texts:
        return ""
    if len(texts) == 1:
        return texts[0]
    try:
        from render import render_pages

        title = pages[0]["title"] or ""
        label = pages[0]["from_label"] or "宝贝"
        for separator in ("\n\n", "\n", ""):
            candidate = separator.join(texts)
            try:
                rendered = render_pages(candidate, label, title)
            except Exception:
                continue
            if len(rendered) == len(pages) and [
                page.text for page in rendered
            ] == texts:
                return candidate
    except Exception:
        pass
    return "\n\n".join(texts)


def next_position(conn: sqlite3.Connection, device_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(position), 0) FROM inbox_queue WHERE device_id = ?",
        (device_id,),
    ).fetchone()
    return int(row[0] or 0) + 1


def trim_active_queue(
    conn: sqlite3.Connection,
    device_id: str,
    max_letters: int = MAX_QUEUE_LETTERS,
) -> list[str]:
    """把超过上限的最旧 active 信永久标记为 evicted，返回被挤出的 letter_id。"""
    if max_letters < 1:
        max_letters = 1
    active = conn.execute(
        """
        SELECT letter_id, position FROM inbox_queue
        WHERE device_id = ? AND state = ?
        ORDER BY position ASC, added_at ASC, letter_id ASC
        """,
        (device_id, STATE_ACTIVE),
    ).fetchall()
    if len(active) <= max_letters:
        return []
    excess = active[: len(active) - max_letters]
    now = utc_now()
    evicted: list[str] = []
    for row in excess:
        conn.execute(
            "UPDATE inbox_queue SET state = ?, updated_at = ? "
            "WHERE device_id = ? AND letter_id = ?",
            (STATE_EVICTED, now, device_id, row["letter_id"]),
        )
        evicted.append(row["letter_id"])
    return evicted


def ensure_queue_entries(
    conn: sqlite3.Connection,
    max_letters: int = MAX_QUEUE_LETTERS,
) -> None:
    """为 loop=0 的信补齐 inbox_queue 条目（首次迁移时按 seq/时间初始化环形队列）。"""
    rows = conn.execute(
        """
        SELECT m.device_id, m.letter_id, m.id, m.page_no, m.title,
               m.from_label, m.text, m.created_at, m.rowid AS _rowid,
               s.seq AS seq
        FROM messages m
        LEFT JOIN outbox_seq s
          ON s.device_id = m.device_id
         AND s.message_id = m.id
         AND s.page_no = m.page_no
        WHERE m.loop = 0 AND m.letter_id IS NOT NULL AND m.letter_id != ''
        ORDER BY m.device_id ASC, m.created_at ASC, m.rowid ASC
        """
    ).fetchall()
    if not rows:
        return

    pages_by_device_letter: dict[tuple[str, str], list[sqlite3.Row]] = {}
    device_order: dict[str, list[str]] = {}
    letter_meta: dict[tuple[str, str], tuple[int, str, int]] = {}
    for row in rows:
        key = (row["device_id"], row["letter_id"])
        pages_by_device_letter.setdefault(key, []).append(row)
        seq = row["seq"]
        rank_seq = int(seq) if seq is not None else 10**18
        if key not in letter_meta:
            device_order.setdefault(row["device_id"], []).append(row["letter_id"])
            letter_meta[key] = (
                rank_seq,
                row["created_at"] or "",
                int(row["_rowid"] or 0),
            )
        else:
            old_seq, old_created, old_rowid = letter_meta[key]
            if (rank_seq, row["created_at"] or "", int(row["_rowid"] or 0)) < (
                old_seq,
                old_created,
                old_rowid,
            ):
                letter_meta[key] = (
                    rank_seq,
                    row["created_at"] or "",
                    int(row["_rowid"] or 0),
                )

    for device_id, letter_ids in device_order.items():
        existing_rows = conn.execute(
            "SELECT letter_id, position FROM inbox_queue WHERE device_id = ?",
            (device_id,),
        ).fetchall()
        existing = {row["letter_id"] for row in existing_rows}
        max_position = max((int(row["position"] or 0) for row in existing_rows), default=0)
        missing = [letter_id for letter_id in letter_ids if letter_id not in existing]
        if missing:
            missing_sorted = sorted(
                missing,
                key=lambda lid: (letter_meta[(device_id, lid)], lid),
            )
            now = utc_now()
            for letter_id in missing_sorted:
                pages = sorted(
                    pages_by_device_letter[(device_id, letter_id)],
                    key=lambda row: (_as_int(row["page_no"], 1), str(row["id"])),
                )
                max_position += 1
                conn.execute(
                    """
                    INSERT OR IGNORE INTO inbox_queue
                        (device_id, letter_id, state, position, text, added_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        device_id,
                        letter_id,
                        STATE_ACTIVE,
                        max_position,
                        reconstruct_letter_text(pages),
                        pages[0]["created_at"] or now,
                        now,
                    ),
                )
        trim_active_queue(conn, device_id, max_letters=max_letters)


def migrate_queue_state(
    conn: sqlite3.Connection,
    max_letters: int = MAX_QUEUE_LETTERS,
) -> None:
    """init_db 时执行：回填 letter_id / seq，并补齐环形队列状态（幂等）。"""
    backfill_letter_ids(conn)
    ensure_outbox_seqs(conn)
    ensure_queue_entries(conn, max_letters=max_letters)


def next_seq_numbers(
    conn: sqlite3.Connection, device_id: str, count: int
) -> list[int]:
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) FROM outbox_seq WHERE device_id = ?",
        (device_id,),
    ).fetchone()
    max_seq = int(row[0] or 0)
    return [max_seq + offset for offset in range(1, count + 1)]


def assign_page_seqs(
    conn: sqlite3.Connection,
    device_id: str,
    pages: list[tuple[str, int]],
) -> list[int]:
    """为新页面分配并写入 outbox_seq（已存在则保留原 seq）。返回对应 seq 列表。"""
    if not pages:
        return []
    existing: dict[tuple[str, int], int] = {}
    for row in conn.execute(
        "SELECT message_id, page_no, seq FROM outbox_seq WHERE device_id = ?",
        (device_id,),
    ):
        existing[(row["message_id"], _as_int(row["page_no"], 1))] = int(row["seq"])
    max_seq = max(existing.values(), default=0)
    result: list[int] = []
    for message_id, page_no in pages:
        key = (message_id, _as_int(page_no, 1))
        seq_value = existing.get(key)
        if seq_value is None:
            max_seq += 1
            seq_value = max_seq
            existing[key] = seq_value
            conn.execute(
                "INSERT OR REPLACE INTO outbox_seq "
                "(device_id, message_id, page_no, seq) VALUES (?, ?, ?, ?)",
                (device_id, message_id, _as_int(page_no, 1), seq_value),
            )
        result.append(seq_value)
    return result


def register_letter(
    conn: sqlite3.Connection,
    *,
    device_id: str,
    letter_id: str,
    full_text: str,
    created_at: str | None = None,
    max_letters: int = MAX_QUEUE_LETTERS,
) -> bool:
    """把一封新信登记进持久环形队列；已存在（含墓碑）则不复活。"""
    existing = conn.execute(
        "SELECT state FROM inbox_queue WHERE device_id = ? AND letter_id = ?",
        (device_id, letter_id),
    ).fetchone()
    if existing is not None:
        return False
    now = utc_now()
    position = next_position(conn, device_id)
    conn.execute(
        """
        INSERT INTO inbox_queue
            (device_id, letter_id, state, position, text, added_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            device_id,
            letter_id,
            STATE_ACTIVE,
            position,
            full_text or "",
            created_at or now,
            now,
        ),
    )
    trim_active_queue(conn, device_id, max_letters=max_letters)
    return True


def active_letter_entries(
    conn: sqlite3.Connection,
    device_id: str,
    *,
    max_letters: int | None = None,
) -> list[sqlite3.Row]:
    rows = conn.execute(
        """
        SELECT * FROM inbox_queue
        WHERE device_id = ? AND state = ?
        ORDER BY position ASC, added_at ASC, letter_id ASC
        """,
        (device_id, STATE_ACTIVE),
    ).fetchall()
    if max_letters is not None and max_letters >= 0 and len(rows) > max_letters:
        rows = rows[-max_letters:] if max_letters > 0 else []
    return rows


def get_queue_entry(
    conn: sqlite3.Connection, device_id: str, letter_id: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM inbox_queue WHERE device_id = ? AND letter_id = ?",
        (device_id, letter_id),
    ).fetchone()


def letter_pages(
    conn: sqlite3.Connection, device_id: str, letter_id: str
) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT * FROM messages
        WHERE device_id = ? AND letter_id = ?
        ORDER BY page_no ASC, rowid ASC
        """,
        (device_id, letter_id),
    ).fetchall()


def page_seq_map(
    conn: sqlite3.Connection, device_id: str
) -> dict[tuple[str, int], int]:
    result: dict[tuple[str, int], int] = {}
    for row in conn.execute(
        "SELECT message_id, page_no, seq FROM outbox_seq WHERE device_id = ?",
        (device_id,),
    ):
        result[(row["message_id"], _as_int(row["page_no"], 1))] = int(row["seq"])
    return result


def build_letter_view(
    conn: sqlite3.Connection,
    device_id: str,
    queue_row: sqlite3.Row,
    seq_map: dict[tuple[str, int], int] | None = None,
) -> dict | None:
    pages = letter_pages(conn, device_id, queue_row["letter_id"])
    if not pages:
        return None
    if seq_map is None:
        seq_map = page_seq_map(conn, device_id)
    first = pages[0]
    seqs = [
        int(seq_map[(page["id"], _as_int(page["page_no"], 1))])
        for page in pages
        if (page["id"], _as_int(page["page_no"], 1)) in seq_map
    ]
    text = queue_row["text"] or reconstruct_letter_text(pages)
    return {
        "letter_id": queue_row["letter_id"],
        "title": first["title"] or "",
        "from_label": first["from_label"] or "",
        "text": text,
        "created_at": first["created_at"],
        "seqs": seqs,
        "page_count": len(pages),
    }


def build_queue_view(
    conn: sqlite3.Connection,
    device_id: str,
    max_letters: int = MAX_QUEUE_LETTERS,
) -> list[dict]:
    seq_map = page_seq_map(conn, device_id)
    entries = active_letter_entries(conn, device_id, max_letters=max_letters)
    queue: list[dict] = []
    for entry in entries:
        item = build_letter_view(conn, device_id, entry, seq_map)
        if item is not None:
            queue.append(item)
    return queue
