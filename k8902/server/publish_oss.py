#!/usr/bin/env python3
"""把本机 DB 里已渲染的 K8902 信件发布到 OSS outbox（供设备直读）。

outbox 约定：
    <prefix>/love/devices/<device_id>/outbox/pages/<page_id>.bin
    <prefix>/love/devices/<device_id>/outbox/manifest.json

manifest.json：
    {
      "version": 1,
      "device_id": "...",
      "generated_at": "2026-...Z",
      "loop":  [{"id","title","from_label","page_no","page_count","url"}...],
      "inbox": [{"seq","id","title","from_label","page_no","page_count","url"}...]
    }

- loop：kind=daughter / loop=1 的循环队列（按入队顺序一页接一页循环）；
- inbox：普通/OSS 来信 loop=0，seq 是持久化在 DB outbox_seq 表的单调递增序号，
  默认只保留最近 MAX_QUEUE_LETTERS（10）封新信组成的环形队列（整封保留全部分页，
  不会把多页长信截断）；队列成员/被挤出/被删除状态持久化在 DB inbox_queue 表，
  更旧或已删除的信从 manifest.inbox 剔除但 DB/outbox 历史对象保留；
- url 均为长期 HTTPS 预签名 URL（默认 10 年，可用 --expires-days 调整）。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import sys
from contextlib import nullcontext
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from oss_inbox import (  # noqa: E402
    DEFAULT_PREFIX,
    OssConfigError,
    OssError,
    load_config,
    oss_put_object,
    outbox_manifest_key,
    outbox_page_key,
    outbox_prefix,
    presign_get_url,
)

LOGGER = logging.getLogger("love.publish")

DEFAULT_EXPIRES_DAYS = 3650
MAX_QUEUE_LETTERS = 10


def _render_page_bytes(conn: sqlite3.Connection, row: sqlite3.Row) -> bytes:
    from app import render_text_pages
    from render import FRAME_BYTES, RenderError

    label = row["from_label"] or "宝贝"
    title = row["title"] or ""
    page_no = max(1, int(row["page_no"] or 1))
    page_count = max(1, int(row["page_count"] or 1))
    text = row["text"] or ""

    if page_count <= 1:
        rendered = render_text_pages(text, label, title)
        if rendered:
            return rendered[0][0]

    letter_id = ""
    try:
        letter_id = row["letter_id"] or ""
    except (IndexError, KeyError):
        letter_id = ""
    if not letter_id:
        letter_id = row["batch_id"] or ""
    if letter_id:
        batch_rows = conn.execute(
            "SELECT text, page_no FROM messages "
            "WHERE device_id = ? AND letter_id = ? "
            "ORDER BY page_no ASC, rowid ASC",
            (row["device_id"], letter_id),
        ).fetchall()
    else:
        batch_rows = conn.execute(
            "SELECT text, page_no FROM messages "
            "WHERE device_id = ? AND created_at = ? AND title = ? "
            "AND page_count = ? AND loop = ? "
            "ORDER BY page_no ASC, rowid ASC",
            (
                row["device_id"],
                row["created_at"],
                title,
                page_count,
                row["loop"],
            ),
        ).fetchall()
    texts = [item["text"] or "" for item in batch_rows] or [text]
    candidates = ["".join(texts), "\n".join(texts), "\n\n".join(texts)]
    fallback: list[tuple[bytes, str]] | None = None
    for candidate in candidates:
        try:
            rendered = render_text_pages(candidate, label, title)
        except (RenderError, ValueError):
            continue
        if fallback is None:
            fallback = rendered
        if len(rendered) == page_count:
            index = min(page_no, len(rendered)) - 1
            return rendered[max(0, index)][0]
    if fallback:
        index = min(page_no, len(fallback)) - 1
        return fallback[max(0, index)][0]
    rendered = render_text_pages(text, label, title)
    frame = rendered[0][0] if rendered else b""
    if len(frame) != FRAME_BYTES:
        raise RenderError(f"重新渲染第 {page_no} 页失败。")
    return frame


def _ensure_page_bytes(
    conn: sqlite3.Connection,
    images_dir: Path,
    row: sqlite3.Row,
    logger: logging.Logger,
) -> bytes:
    from render import FRAME_BYTES, RenderError

    message_id = row["id"]
    bin_path = images_dir / f"{message_id}.bin"
    if bin_path.is_file():
        try:
            data = bin_path.read_bytes()
        except OSError:
            data = b""
        if len(data) == FRAME_BYTES:
            return data
    logger.warning("outbox 点阵缺失或损坏，重新渲染：%s", message_id)
    data = _render_page_bytes(conn, row)
    if len(data) != FRAME_BYTES:
        raise RenderError(f"点阵大小异常：{message_id}.bin -> {len(data)}")
    try:
        images_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = images_dir / f".{message_id}.bin.tmp"
        tmp_path.write_bytes(data)
        os.replace(tmp_path, bin_path)
    except OSError as exc:
        logger.warning("写回重新渲染的点阵失败：%s（%s）", message_id, exc)
    return data


def _page_item(row: sqlite3.Row, url: str, seq: int | None = None) -> dict:
    item = {}
    if seq is not None:
        item["seq"] = int(seq)
    item.update(
        {
            "id": row["id"],
            "title": row["title"] or "",
            "from_label": row["from_label"] or "",
            "page_no": max(1, int(row["page_no"] or 1)),
            "page_count": max(1, int(row["page_count"] or 1)),
            "url": url,
        }
    )
    return item


def publish_device(
    data_dir: str | Path,
    device_id: str,
    *,
    config: dict | None = None,
    expires_days: int = DEFAULT_EXPIRES_DAYS,
    max_letters: int = MAX_QUEUE_LETTERS,
    include_loop: bool = False,
    prefix: str | None = None,
    env_file: str | None = None,
    logger: logging.Logger | None = None,
    acquire_lock: bool = True,
) -> dict:
    """把设备的新来信队列发布到 OSS outbox。

    默认只发布 loop=0 的新信（Flash inbox/新投递），manifest.loop 默认为空；
    如显式传 include_loop=True 才把 DB 中 loop=1 的循环队列也发布进去。
    manifest.inbox 只发布 DB inbox_queue 中 active 的最近 max_letters 封新信
    （默认 10），按“信”为单位整封保留全部分页；被挤出/删除的信不会因为重复
    publish 或临时调整 --max-letters 而复活。
    """
    log = logger or LOGGER
    from app import _connect, init_db, utc_now

    try:
        days = int(expires_days)
    except (TypeError, ValueError) as exc:
        raise ValueError("expires_days 必须是正整数。") from exc
    if isinstance(expires_days, bool) or days <= 0:
        raise ValueError("expires_days 必须是正整数。")
    expires_seconds = days * 24 * 60 * 60
    try:
        queue_letters = int(max_letters)
    except (TypeError, ValueError) as exc:
        raise ValueError("max_letters 必须是正整数。") from exc
    if isinstance(max_letters, bool) or queue_letters <= 0:
        raise ValueError("max_letters 必须是正整数。")

    if config is None:
        overrides = {"prefix": prefix} if prefix is not None else None
        config = load_config(overrides=overrides, env_file=env_file)
    elif prefix is not None:
        config = dict(config)
        config["prefix"] = prefix.strip().strip("/") or DEFAULT_PREFIX
    if not config.get("configured"):
        raise OssConfigError(
            "缺少 OSS 配置："
            + "、".join(config.get("missing", []))
            + "\n可设置环境变量，或写入 .env / ~/.config/flash/oss.env。"
        )

    directory = Path(data_dir).expanduser().resolve()
    if acquire_lock:
        from publish_lock import publish_lock

        lock_ctx = publish_lock(directory)
    else:
        lock_ctx = nullcontext()
    with lock_ctx:
        return _publish_device_locked(
            directory,
            device_id,
            config=config,
            expires_days=days,
            expires_seconds=expires_seconds,
            queue_letters=queue_letters,
            include_loop=include_loop,
            logger=log,
        )


def _publish_device_locked(
    directory: Path,
    device_id: str,
    *,
    config: dict,
    expires_days: int,
    expires_seconds: int,
    queue_letters: int,
    include_loop: bool,
    logger: logging.Logger,
) -> dict:
    log = logger
    from app import _connect, init_db, utc_now

    init_db(directory)
    images_dir = directory / "images"
    conn = _connect(directory / "love.sqlite3")
    try:
        device_row = conn.execute(
            "SELECT 1 FROM devices WHERE id = ?", (device_id,)
        ).fetchone()
        if device_row is None:
            raise ValueError(f"设备 {device_id} 不存在；请先 seed/创建设备。")

        base_select = (
            "SELECT id, device_id, from_label, text, title, page_no, page_count, "
            "loop, batch_id, letter_id, created_at FROM messages "
            "WHERE device_id = ? AND loop = ? ORDER BY created_at ASC, rowid ASC"
        )
        loop_rows = (
            conn.execute(base_select, (device_id, 1)).fetchall()
            if include_loop
            else []
        )

        page_uploads: list[tuple[str, bytes]] = []
        loop_items: list[dict] = []
        for row in loop_rows:
            data = _ensure_page_bytes(conn, images_dir, row, log)
            page_key = outbox_page_key(config, device_id, row["id"])
            url = presign_get_url(config, page_key, expires_seconds)
            page_uploads.append((page_key, data))
            loop_items.append(_page_item(row, url))

        from queue_state import (
            active_letter_entries,
            assign_page_seqs,
            letter_pages,
            page_seq_map,
        )

        # 持久环形队列：只发布 active 成员（被挤出/删除的信永不补位复活）。
        # max_letters 只限制本次 manifest 展示的最近 N 封；不改变持久队列成员，
        # 因此临时用 --max-letters 缩小发布不会造成旧信复活或成员丢失。
        queue_entries = active_letter_entries(conn, device_id)
        if len(queue_entries) > queue_letters:
            selected_entries = queue_entries[-queue_letters:]
        else:
            selected_entries = list(queue_entries)

        seq_map = page_seq_map(conn, device_id)
        selected_records: list[dict] = []
        missing_seq_pages: list[tuple[str, int]] = []
        selected_letter_ids: set[str] = set()
        for entry in selected_entries:
            pages = letter_pages(conn, device_id, entry["letter_id"])
            if not pages:
                continue
            selected_letter_ids.add(entry["letter_id"])
            for row in pages:
                page_no = max(1, int(row["page_no"] or 1))
                key = (row["id"], page_no)
                seq_value = seq_map.get(key)
                if seq_value is None:
                    missing_seq_pages.append(key)
                selected_records.append({"row": row, "seq": seq_value, "key": key})

        if missing_seq_pages:
            assign_page_seqs(conn, device_id, missing_seq_pages)
            seq_map = page_seq_map(conn, device_id)
            for record in selected_records:
                if record["seq"] is None:
                    record["seq"] = seq_map.get(record["key"])
        selected_records = [
            record for record in selected_records if record["seq"] is not None
        ]
        selected_records.sort(key=lambda rec: int(rec["seq"]))

        total_pages_row = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE device_id = ? AND loop = 0",
            (device_id,),
        ).fetchone()
        inbox_total_pages = int(total_pages_row[0] or 0)

        inbox_items: list[dict] = []
        for record in selected_records:
            row = record["row"]
            data = _ensure_page_bytes(conn, images_dir, row, log)
            page_key = outbox_page_key(config, device_id, row["id"])
            url = presign_get_url(config, page_key, expires_seconds)
            page_uploads.append((page_key, data))
            inbox_items.append(_page_item(row, url, seq=record["seq"]))

        manifest = {
            "version": 1,
            "device_id": device_id,
            "generated_at": utc_now(),
            "loop": loop_items,
            "inbox": inbox_items,
        }
        manifest_key = outbox_manifest_key(config, device_id)
        manifest_url = presign_get_url(config, manifest_key, expires_seconds)

        for page_key, data in page_uploads:
            oss_put_object(config, page_key, data, "application/octet-stream")
        manifest_bytes = json.dumps(
            manifest, ensure_ascii=False, indent=2
        ).encode("utf-8")
        oss_put_object(config, manifest_key, manifest_bytes, "application/json")

        conn.commit()

        return {
            "device_id": device_id,
            "prefix": config.get("prefix", DEFAULT_PREFIX),
            "outbox_prefix": outbox_prefix(config, device_id),
            "manifest_key": manifest_key,
            "manifest_url": manifest_url,
            "manifest": manifest,
            "pages_uploaded": len(page_uploads),
            "loop_pages": len(loop_items),
            "inbox_pages": len(inbox_items),
            "inbox_total_pages": inbox_total_pages,
            "inbox_kept_notes": len(selected_letter_ids),
            "inbox_trimmed_pages": max(0, inbox_total_pages - len(inbox_items)),
            "max_letters": queue_letters,
            "expires_days": expires_days,
            "include_loop": bool(include_loop),
        }
    finally:
        conn.close()


publish_outbox = publish_device


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把本机 K8902 消息队列发布到 OSS outbox（manifest + 预渲染 pages）"
    )
    parser.add_argument("--device", "--device-id", dest="device", required=True, help="设备 IMEI / device_id")
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("LOVE_DATA_DIR"),
        help="数据目录（默认 k8902/server/data 或环境变量 LOVE_DATA_DIR）",
    )
    parser.add_argument("--env-file", default=None, help="指定 .env / oss.env 文件路径")
    parser.add_argument("--prefix", default=None, help="覆盖 OSS prefix（默认 flash）")
    parser.add_argument(
        "--expires-days",
        type=int,
        default=DEFAULT_EXPIRES_DAYS,
        help="预签名 URL 有效期天数（默认 3650 天，约 10 年）",
    )
    parser.add_argument(
        "--max-letters",
        type=int,
        default=MAX_QUEUE_LETTERS,
        help="manifest.inbox 只保留最近 N 封新信（整封保留全部分页，默认 10）",
    )
    parser.add_argument(
        "--include-loop",
        action="store_true",
        help="可选：把 DB 中 loop=1 的历史循环信也发布到 manifest.loop（默认不发布，loop 为空）",
    )
    args = parser.parse_args(argv)

    overrides = {"prefix": args.prefix} if args.prefix is not None else None
    try:
        config = load_config(overrides=overrides, env_file=args.env_file)
        from app import data_dir_from_env_or_arg

        data_dir = data_dir_from_env_or_arg(args.data_dir)
        result = publish_device(
            data_dir,
            args.device,
            config=config,
            expires_days=args.expires_days,
            max_letters=args.max_letters,
            include_loop=args.include_loop,
        )
    except (OssError, ValueError, OSError, sqlite3.Error) as exc:
        print(f"发布失败：{exc}", file=sys.stderr)
        return 1

    print(f"OSS outbox 发布完成：设备 {result['device_id']}")
    print(f"  outbox prefix: {result['outbox_prefix']}")
    print(
        f"  loop {result['loop_pages']} 页；inbox {result['inbox_pages']} 页"
        f"（保留最近 {result['inbox_kept_notes']} 封 / 上限 {result['max_letters']} 封，"
        f"裁剪 {result['inbox_trimmed_pages']} 页）；"
        f"上传 pages {result['pages_uploaded']} 个"
    )
    print(f"  manifest key: {result['manifest_key']}")
    print(f"MANIFEST_URL={result['manifest_url']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
