#!/usr/bin/env python3
"""把本机私有的 daughter_letters.json 上传到 Flash 兼容的 OSS 收件箱。

上传路径与 oss_inbox.py 约定一致：
    <prefix>/love/devices/<device_id>/inbox/<timestamp>-<id>.json

配置读取顺序：命令行参数 > LOVE_OSS_* / FLASH_OSS_* 环境变量 > .env 或
~/.config/flash/oss.env（与 tools/flash_push.py 兼容）。本脚本不会打印密钥，
也不修改/提交本地信件 JSON。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from oss_inbox import (  # noqa: E402
    OssError,
    inbox_prefix,
    load_config,
    oss_put_object,
)
from render import RenderError, validate_long_text  # noqa: E402
from seed_letters import load_letters  # noqa: E402


def build_upload_items(
    letters: list[dict], device_id: str, base_ms: int
) -> list[tuple[str, dict]]:
    items: list[tuple[str, dict]] = []
    for offset, entry in enumerate(letters):
        text = validate_long_text(entry["text"])
        order = entry["order"]
        title = entry["title"]
        from_label = entry["from_label"]
        digest = hashlib.sha1(
            (title + "\n" + text).encode("utf-8")
        ).hexdigest()[:8]
        item_id = f"daughter-{order:02d}-{digest}"
        created = int(base_ms) + offset
        payload = {
            "id": item_id,
            "device": device_id,
            "title": title,
            "from_label": from_label,
            "text": text,
            "kind": "daughter",
            "created": created,
        }
        items.append((item_id, payload))
    return items


def upload_letters(
    json_path: str | Path,
    device_id: str,
    *,
    prefix: str | None = None,
    dry_run: bool = False,
    env_file: str | None = None,
    overrides: dict | None = None,
    base_ms: int | None = None,
) -> dict:
    letters = load_letters(json_path)
    config_overrides = dict(overrides or {})
    if prefix is not None:
        config_overrides["prefix"] = prefix
    config = load_config(overrides=config_overrides, env_file=env_file)
    if not dry_run and not config.get("configured"):
        raise OssError(
            "缺少 OSS 配置："
            + "、".join(config.get("missing", []))
            + "\n可设置环境变量，或写入 .env / ~/.config/flash/oss.env。"
        )
    prefix_path = inbox_prefix(config, device_id)
    base_ms = int(time.time() * 1000) if base_ms is None else int(base_ms)
    items = build_upload_items(letters, device_id, base_ms)

    uploaded: list[dict] = []
    for item_id, payload in items:
        key = f"{prefix_path}{payload['created']}-{item_id}.json"
        result = {
            "id": item_id,
            "key": key,
            "title": payload["title"],
            "chars": len(payload["text"]),
            "created": payload["created"],
        }
        if not dry_run:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            oss_put_object(config, key, body, "application/json")
        uploaded.append(result)
    return {
        "dry_run": dry_run,
        "device_id": device_id,
        "prefix_path": prefix_path,
        "items": uploaded,
        "total_chars": sum(item["chars"] for item in uploaded),
        "public_config": {
            "bucket": config.get("bucket", ""),
            "endpoint": config.get("endpoint", ""),
            "prefix": config.get("prefix", ""),
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把 daughter_letters.json 上传到 Flash 兼容的 OSS 收件箱"
    )
    parser.add_argument("--device", required=True, help="目标设备 IMEI / device_id")
    parser.add_argument(
        "--json",
        default=str(SERVER_DIR / "data" / "daughter_letters.json"),
        help="信件 JSON 路径（默认 data/daughter_letters.json）",
    )
    parser.add_argument("--prefix", default=None, help="覆盖 OSS prefix（默认 flash）")
    parser.add_argument("--dry-run", action="store_true", help="只打印上传 key，不实际上传")
    parser.add_argument("--env-file", default=None, help="指定 .env / oss.env 文件路径")
    parser.add_argument("--ak")
    parser.add_argument("--sk")
    parser.add_argument("--bucket")
    parser.add_argument("--endpoint")
    args = parser.parse_args(argv)

    overrides = {
        "ak": args.ak,
        "sk": args.sk,
        "bucket": args.bucket,
        "endpoint": args.endpoint,
    }
    try:
        summary = upload_letters(
            args.json,
            args.device,
            prefix=args.prefix,
            dry_run=args.dry_run,
            env_file=args.env_file,
            overrides=overrides,
        )
    except (OssError, RenderError, ValueError, OSError) as exc:
        print(f"上传失败：{exc}", file=sys.stderr)
        return 1

    mode = "预览（dry-run，未上传）" if summary["dry_run"] else "已上传"
    print(f"OSS 收件箱上传{mode}：设备 {summary['device_id']}")
    print(f"  inbox prefix: {summary['prefix_path']}")
    if summary["public_config"].get("bucket"):
        print(
            f"  OSS: bucket={summary['public_config']['bucket']} "
            f"endpoint={summary['public_config']['endpoint']} "
            f"prefix={summary['public_config']['prefix']}"
        )
    for item in summary["items"]:
        print(
            f"  - {item['key']} -> {item['title']}（{item['chars']} 字）"
        )
    print(
        f"共 {len(summary['items'])} 封信 / {summary['total_chars']} 字；"
        "设备下次 /next 或运行 oss_inbox.py 时会自动分页入队。"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
