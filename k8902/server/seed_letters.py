#!/usr/bin/env python3
"""把本机私有的「给女儿的信」JSON 分页入队到 K8902 设备。

用法：
    python3 seed_letters.py --json data/daughter_letters.json \
        --device 860000000000001 --name 女儿工牌 --label 爸爸
    python3 seed_letters.py --json data/daughter_letters.json --device TESTIMEI \
        --token dev_test --data-dir /tmp/love-data

说明：
- JSON 为本地私有数据，`data/` 已 gitignore，请勿提交到 git；
- 每封信分页成多屏，kind='daughter'、loop=1，设备读完最后一页后自动回到第一封；
- 可重复运行：同一设备已有的 daughter / loop=1 消息会先被清掉再重新入队。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from app import (  # noqa: E402
    _connect,
    data_dir_from_env_or_arg,
    ensure_device,
    init_db,
    public_base_url,
    render_text_pages,
    store_rendered_pages,
    utc_now,
)
from render import FontError, RenderError, normalize_label, normalize_title  # noqa: E402


def load_letters(json_path: str | Path, label: str | None = None) -> list[dict]:
    path = Path(json_path).expanduser()
    if not path.is_file():
        raise ValueError(f"找不到信件 JSON：{path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"信件 JSON 解析失败：{exc}") from exc
    if not isinstance(raw, list) or not raw:
        raise ValueError("信件 JSON 应为非空数组：[{\"order\":1,...}, ...]。")

    letters: list[dict] = []
    seen_orders: set[int] = set()
    for index, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {index} 条不是对象。")
        order = item.get("order", index)
        if isinstance(order, bool) or not isinstance(order, int):
            raise ValueError(f"第 {index} 条的 order 应为整数。")
        if order in seen_orders:
            raise ValueError(f"order={order} 重复。")
        seen_orders.add(order)
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"order={order} 的正文为空。")
        title = normalize_title(item.get("title", ""))
        from_label = label or item.get("from_label") or "爸爸"
        if not isinstance(from_label, str):
            raise ValueError(f"order={order} 的 from_label 格式不对。")
        from_label = normalize_label(from_label, "爸爸")
        letters.append(
            {
                "order": order,
                "title": title,
                "from_label": from_label,
                "text": text,
            }
        )
    letters.sort(key=lambda entry: entry["order"])
    return letters


def seed_letters(
    json_path: str | Path,
    device_id: str,
    *,
    name: str = "女儿工牌",
    label: str | None = None,
    token: str | None = None,
    data_dir: str | Path | None = None,
    base_url: str | None = None,
) -> dict:
    letters = load_letters(json_path, label=label)
    invite_label = label or letters[0]["from_label"] or "爸爸"

    # 先把全部信件渲染好，避免中途渲染失败把旧信件清理掉。
    rendered_letters: list[tuple[dict, list[tuple[bytes, str]]]] = []
    total_pages = 0
    for entry in letters:
        pages = render_text_pages(entry["text"], entry["from_label"], entry["title"])
        rendered_letters.append((entry, pages))
        total_pages += len(pages)

    directory = data_dir_from_env_or_arg(data_dir)
    init_db(directory)
    info = ensure_device(
        directory,
        device_id,
        name=name or "女儿工牌",
        label=invite_label,
        token=token,
    )

    images_dir = directory / "images"
    conn = _connect(directory / "love.sqlite3")
    written_paths: list[Path] = []
    old_ids: list[str] = []
    try:
        conn.execute("BEGIN IMMEDIATE")
        old_ids = [
            row["id"]
            for row in conn.execute(
                "SELECT id FROM messages WHERE device_id = ? "
                "AND (kind = 'daughter' OR loop = 1)",
                (device_id,),
            )
        ]
        conn.execute(
            "DELETE FROM messages WHERE device_id = ? "
            "AND (kind = 'daughter' OR loop = 1)",
            (device_id,),
        )
        now = utc_now()
        for entry, pages in rendered_letters:
            store_rendered_pages(
                conn,
                images_dir,
                device_id=device_id,
                invite_token=info["invite_token"],
                rendered=pages,
                label=entry["from_label"],
                title=entry["title"],
                kind="daughter",
                loop=1,
                created_at=now,
                commit=False,
                written_paths=written_paths,
            )
        conn.commit()
    except Exception:
        conn.rollback()
        for path in written_paths:
            path.unlink(missing_ok=True)
        raise
    finally:
        conn.close()

    for old_id in old_ids:
        (images_dir / f"{old_id}.bin").unlink(missing_ok=True)

    summary = {
        "device": info,
        "letters": [
            {
                "order": entry["order"],
                "title": entry["title"],
                "from_label": entry["from_label"],
                "pages": len(pages),
                "chars": sum(len(page_text) for _frame, page_text in pages),
            }
            for entry, pages in rendered_letters
        ],
        "total_pages": total_pages,
        "removed_old_messages": len(old_ids),
        "base_url": base_url or public_base_url(),
        "data_dir": str(directory),
    }
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把「给女儿的信」JSON 分页导入 K8902 服务端（kind=daughter, loop=1）"
    )
    parser.add_argument("--json", required=True, help="daughter_letters.json 路径")
    parser.add_argument("--device", required=True, help="设备 IMEI / device_id")
    parser.add_argument("--name", default="女儿工牌", help="设备名称（默认：女儿工牌）")
    parser.add_argument(
        "--label",
        default=None,
        help="来源标签（默认取 JSON 的 from_label，通常为「爸爸」）",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="指定设备 token（仅新建设备时使用；不指定则随机生成并打印）",
    )
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("LOVE_DATA_DIR"),
        help="数据目录（默认 k8902/server/data 或环境变量 LOVE_DATA_DIR）",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="打印投信链接使用的服务地址（默认取环境变量 LOVE_PUBLIC_URL 或 http://127.0.0.1:5000）",
    )
    args = parser.parse_args(argv)

    try:
        summary = seed_letters(
            args.json,
            args.device,
            name=args.name,
            label=args.label,
            token=args.token,
            data_dir=args.data_dir,
            base_url=args.base_url,
        )
    except (ValueError, RenderError, FontError, OSError, sqlite3.Error) as exc:
        print(f"导入失败：{exc}", file=sys.stderr)
        return 1

    info = summary["device"]
    base_url = summary["base_url"].rstrip("/")
    print("=" * 64)
    print("「来自爱的信」给女儿的信 · 导入完成（本机私有数据，请勿提交 git）")
    print(f"  数据目录:      {summary['data_dir']}")
    if info["created"]:
        print(f"  已创建设备:    {info['device_id']}（{info['device_name']}）")
        if info.get("token_generated"):
            print("  设备 token 为随机生成，请妥善保存。")
        else:
            print("  设备 token 使用命令行指定值。")
    else:
        print(f"  设备已存在:    {info['device_id']}（{info['device_name']}）")
    print(f"  device_token:  {info['device_token']}")
    print(f"  invite_token:  {info['invite_token']}")
    print(f"  投信链接:      {base_url}/send/{info['invite_token']}")
    print(
        f"  固件 config:   BASE_URL = \"{base_url}\"  DEVICE_TOKEN = \"{info['device_token']}\""
    )
    print("-" * 64)
    for letter in summary["letters"]:
        print(
            f"  #{letter['order']:02d} {letter['title']} · "
            f"{letter['chars']} 字 / {letter['pages']} 页（来自 · {letter['from_label']}）"
        )
    print("-" * 64)
    print(
        f"已入队 {len(summary['letters'])} 封信，共 {summary['total_pages']} 页"
        f"（kind=daughter, loop=1）；清理旧 daughter/loop 消息 "
        f"{summary['removed_old_messages']} 条。"
    )
    print("=" * 64)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
