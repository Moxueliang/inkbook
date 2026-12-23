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
  不会把多页长信截断），更旧的信从 manifest.inbox 剔除但 DB/outbox 历史对象保留；
- url 均为长期 HTTPS 预签名 URL（默认 10 年，可用 --expires-days 调整）。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import sys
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

    batch_id = row["batch_id"] or ""
    if batch_id:
        batch_rows = conn.execute(
            "SELECT text, page_no FROM messages "
            "WHERE device_id = ? AND batch_id = ? "
            "ORDER BY page_no ASC, rowid ASC",
            (row["device_id"], batch_id),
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
) -> dict:
    """把设备的新来信队列发布到 OSS outbox。

    默认只发布 loop=0 的新信（Flash inbox/新投递），manifest.loop 默认为空；
    如显式传 include_loop=True 才把 DB 中 loop=1 的循环队列也发布进去。
    manifest.inbox 只保留最近 max_letters 封新信（默认 10），按“信”为单位整封保留
    全部分页，更旧的信不再出现在 manifest.inbox（不删除 DB/outbox 历史对象）。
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
            "loop, batch_id, created_at FROM messages "
            "WHERE device_id = ? AND loop = ? ORDER BY created_at ASC, rowid ASC"
        )
        loop_rows = (
            conn.execute(base_select, (device_id, 1)).fetchall()
            if include_loop
            else []
        )
        inbox_rows = conn.execute(base_select, (device_id, 0)).fetchall()

        page_uploads: list[tuple[str, bytes]] = []
        loop_items: list[dict] = []
        for row in loop_rows:
            data = _ensure_page_bytes(conn, images_dir, row, log)
            page_key = outbox_page_key(config, device_id, row["id"])
            url = presign_get_url(config, page_key, expires_seconds)
            page_uploads.append((page_key, data))
            loop_items.append(_page_item(row, url))

        seq_map: dict[tuple[str, int], int] = {}
        max_seq = 0
        for item in conn.execute(
            "SELECT message_id, page_no, seq FROM outbox_seq WHERE device_id = ?",
            (device_id,),
        ):
            page_no = max(1, int(item["page_no"] or 1))
            seq_value = int(item["seq"])
            seq_map[(item["message_id"], page_no)] = seq_value
            if seq_value > max_seq:
                max_seq = seq_value

        new_seq_rows: list[tuple[str, str, int, int]] = []
        inbox_records: list[dict] = []
        for row in inbox_rows:
            page_no = max(1, int(row["page_no"] or 1))
            key = (row["id"], page_no)
            seq_value = seq_map.get(key)
            if seq_value is None:
                max_seq += 1
                seq_value = max_seq
                seq_map[key] = seq_value
                new_seq_rows.append((device_id, row["id"], page_no, seq_value))
            inbox_records.append({"row": row, "seq": seq_value})

        batches: list[dict] = []
        batch_map: dict[str, dict] = {}
        for record in inbox_records:
            row = record["row"]
            batch_key = row["batch_id"] or f"msg:{row['id']}"
            batch = batch_map.get(batch_key)
            if batch is None:
                batch = {"key": batch_key, "pages": []}
                batch_map[batch_key] = batch
                batches.append(batch)
            batch["pages"].append(record)
        for batch in batches:
            batch["pages"].sort(key=lambda rec: rec["seq"])
        batches.sort(key=lambda b: max(rec["seq"] for rec in b["pages"]))

        # 环形队列只保留最近 max_letters 封“新信”：按入队顺序取最后几封，
        # 整封保留全部分页（不按页数截断多页长信），剔除更旧的信。
        if len(batches) > queue_letters:
            selected_batches = batches[-queue_letters:]
        else:
            selected_batches = list(batches)
        selected_records = [
            record for batch in selected_batches for record in batch["pages"]
        ]
        selected_records.sort(key=lambda rec: rec["seq"])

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

        if new_seq_rows:
            conn.executemany(
                "INSERT OR REPLACE INTO outbox_seq "
                "(device_id, message_id, page_no, seq) VALUES (?, ?, ?, ?)",
                new_seq_rows,
            )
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
            "inbox_total_pages": len(inbox_records),
            "inbox_kept_notes": len(selected_batches),
            "inbox_trimmed_pages": len(inbox_records) - len(inbox_items),
            "max_letters": queue_letters,
            "expires_days": days,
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
