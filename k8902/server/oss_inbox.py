#!/usr/bin/env python3
"""从阿里云 OSS 读取 Flash 投递到 K8902 设备的收件箱消息。

约定（与 Flash 侧对齐）：
    key = <LOVE_OSS_PREFIX>/love/devices/<device_id>/inbox/<timestamp>-<id>.json
    例如 flash/love/devices/860000000000001/inbox/1797940000000-note123.json

JSON 字段：
    {"id": "...", "device": "<device_id>", "title": "...", "from_label": "...",
     "text": "纯文本正文", "kind": "note", "created": 1797940000000}

本模块只用 Python 标准库实现阿里云 OSS V1 签名（ListObjects / GetObject / PutObject），
不引入第三方依赖；密钥只从环境变量 / .env 文件读取，绝不打印。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import sys
import time
import xml.etree.ElementTree as ET
from contextlib import nullcontext
from email.utils import formatdate
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

SERVER_DIR = Path(__file__).resolve().parent
REPO_ROOT = SERVER_DIR.parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

LOGGER = logging.getLogger("love.oss")

DEFAULT_PREFIX = "flash"
DEFAULT_TIMEOUT = 10.0
DEFAULT_PRESIGN_SECONDS = 3650 * 24 * 60 * 60  # 10 年
DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
PAGE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")

ENV_LOVE = {
    "ak": "LOVE_OSS_ACCESS_KEY_ID",
    "sk": "LOVE_OSS_ACCESS_KEY_SECRET",
    "bucket": "LOVE_OSS_BUCKET",
    "endpoint": "LOVE_OSS_ENDPOINT",
    "prefix": "LOVE_OSS_PREFIX",
}
ENV_FLASH = {
    "ak": "FLASH_OSS_AK",
    "sk": "FLASH_OSS_SK",
    "bucket": "FLASH_OSS_BUCKET",
    "endpoint": "FLASH_OSS_ENDPOINT",
    "prefix": "FLASH_OSS_PREFIX",
}


class OssError(RuntimeError):
    """OSS 请求或配置错误（消息中不含密钥）。"""


class OssConfigError(OssError):
    """OSS 配置缺失。"""


class InboxPayloadError(ValueError):
    """单个 OSS inbox JSON 内容不合法。"""


def _truthy(value: object) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "on", "y")


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return values
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] in ("'", '"') and value[-1] == value[0]:
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def _default_env_files() -> list[Path]:
    candidates = [
        Path.cwd() / ".env",
        SERVER_DIR / ".env",
        SERVER_DIR.parent / ".env",
        REPO_ROOT / ".env",
        Path.home() / ".config" / "flash" / "oss.env",
    ]
    seen: set[str] = set()
    result: list[Path] = []
    for path in candidates:
        key = str(path)
        if key not in seen:
            seen.add(key)
            result.append(path)
    return result


def load_config(
    overrides: dict[str, str | None] | None = None,
    env_file: str | Path | None = None,
) -> dict:
    """解析 OSS 配置：命令行参数 > 环境变量 > .env / Flash oss.env。"""
    overrides = overrides or {}
    file_values: dict[str, str] = {}

    explicit_env_file = env_file if env_file is not None else os.environ.get(
        "LOVE_OSS_ENV_FILE"
    )
    if explicit_env_file is not None:
        path = Path(explicit_env_file).expanduser()
        if path.is_file():
            file_values.update(_read_env_file(path))
    else:
        for path in _default_env_files():
            if path.is_file():
                for key, value in _read_env_file(path).items():
                    file_values.setdefault(key, value)

    def pick(field: str) -> str:
        value = overrides.get(field)
        if value is not None and str(value).strip():
            return str(value).strip()
        for env_map in (ENV_LOVE, ENV_FLASH):
            value = os.environ.get(env_map[field], "")
            if value.strip():
                return value.strip()
        for env_map in (ENV_LOVE, ENV_FLASH):
            value = file_values.get(env_map[field], "")
            if value.strip():
                return value.strip()
        return ""

    ak = pick("ak")
    sk = pick("sk")
    bucket = pick("bucket")
    endpoint = pick("endpoint").rstrip("/")
    prefix = pick("prefix").strip().strip("/") or DEFAULT_PREFIX

    timeout_raw = os.environ.get("LOVE_OSS_TIMEOUT", "").strip()
    try:
        timeout = float(timeout_raw) if timeout_raw else DEFAULT_TIMEOUT
        if timeout <= 0:
            timeout = DEFAULT_TIMEOUT
    except ValueError:
        timeout = DEFAULT_TIMEOUT

    raw_path_style = os.environ.get("LOVE_OSS_PATH_STYLE", "").strip()
    if raw_path_style:
        path_style: bool | None = _truthy(raw_path_style)
    else:
        path_style = None

    missing: list[str] = []
    if not ak:
        missing.append("LOVE_OSS_ACCESS_KEY_ID（或 FLASH_OSS_AK）")
    if not sk:
        missing.append("LOVE_OSS_ACCESS_KEY_SECRET（或 FLASH_OSS_SK）")
    if not bucket:
        missing.append("LOVE_OSS_BUCKET（或 FLASH_OSS_BUCKET）")
    if not endpoint:
        missing.append("LOVE_OSS_ENDPOINT（或 FLASH_OSS_ENDPOINT）")

    return {
        "ak": ak,
        "sk": sk,
        "bucket": bucket,
        "endpoint": endpoint,
        "prefix": prefix,
        "path_style": path_style,
        "timeout": timeout,
        "missing": missing,
        "configured": not missing,
    }


def public_config_summary(config: dict) -> dict:
    """返回可安全打印/记录的配置摘要（不含 AK/SK）。"""
    return {
        "bucket": config.get("bucket", ""),
        "endpoint": config.get("endpoint", ""),
        "prefix": config.get("prefix", DEFAULT_PREFIX),
        "configured": bool(config.get("configured")),
    }


def inbox_prefix(config: dict, device_id: str) -> str:
    if not DEVICE_ID_RE.match(device_id):
        raise ValueError("device_id 只能包含字母、数字、下划线、点和短横线（1–64 位）。")
    prefix = (config.get("prefix") or DEFAULT_PREFIX).strip().strip("/")
    return f"{prefix}/love/devices/{device_id}/inbox/"


def outbox_prefix(config: dict, device_id: str) -> str:
    if not DEVICE_ID_RE.match(device_id):
        raise ValueError("device_id 只能包含字母、数字、下划线、点和短横线（1–64 位）。")
    prefix = (config.get("prefix") or DEFAULT_PREFIX).strip().strip("/")
    return f"{prefix}/love/devices/{device_id}/outbox/"


def outbox_manifest_key(config: dict, device_id: str) -> str:
    return outbox_prefix(config, device_id) + "manifest.json"


def outbox_page_key(config: dict, device_id: str, page_id: str) -> str:
    if not PAGE_ID_RE.match(page_id):
        raise ValueError("page_id 只能包含字母、数字、下划线、点和短横线（1–128 位）。")
    return outbox_prefix(config, device_id) + f"pages/{page_id}.bin"


def _url_parts(config: dict) -> tuple[str, str, str, bool]:
    raw = (config.get("endpoint") or "").strip().rstrip("/")
    if not raw:
        raise OssConfigError("缺少 OSS endpoint（LOVE_OSS_ENDPOINT / FLASH_OSS_ENDPOINT）。")
    if "://" in raw:
        scheme, rest = raw.split("://", 1)
    else:
        scheme, rest = "https", raw
    host = rest.split("/", 1)[0].strip()
    if not host:
        raise OssConfigError("OSS endpoint 格式不正确。")
    bucket = (config.get("bucket") or "").strip()
    if not bucket:
        raise OssConfigError("缺少 OSS bucket（LOVE_OSS_BUCKET / FLASH_OSS_BUCKET）。")
    path_style = config.get("path_style")
    if path_style is None:
        hostname = host.split(":")[0].lower()
        path_style = hostname in ("localhost", "127.0.0.1", "::1") or hostname.startswith(
            "127."
        )
    return scheme, host, bucket, bool(path_style)


def _object_url(config: dict, key: str) -> str:
    scheme, host, bucket, path_style = _url_parts(config)
    encoded_key = quote(key, safe="/")
    if path_style:
        return f"{scheme}://{host}/{quote(bucket, safe='')}/{encoded_key}"
    if host.split(".")[0].lower() == bucket.lower():
        return f"{scheme}://{host}/{encoded_key}"
    return f"{scheme}://{bucket}.{host}/{encoded_key}"


def _list_url(config: dict, prefix: str, marker: str = "", max_keys: int = 1000) -> str:
    scheme, host, bucket, path_style = _url_parts(config)
    if path_style:
        base = f"{scheme}://{host}/{quote(bucket, safe='')}"
    elif host.split(".")[0].lower() == bucket.lower():
        base = f"{scheme}://{host}"
    else:
        base = f"{scheme}://{bucket}.{host}"
    params: dict[str, str] = {"prefix": prefix, "max-keys": str(max_keys)}
    if marker:
        params["marker"] = marker
    query = urlencode(params, quote_via=quote, safe="")
    return f"{base}/?{query}"


def _sign(secret: str, to_sign: str) -> str:
    digest = hmac.new(
        secret.encode("utf-8"), to_sign.encode("utf-8"), hashlib.sha1
    ).digest()
    return base64.b64encode(digest).decode("ascii")


def presign_get_url(
    config: dict, key: str, expires_seconds: int = DEFAULT_PRESIGN_SECONDS
) -> str:
    """生成阿里云 OSS V1 QueryString 预签名 GET URL（强制 https）。

    签名串：GET\\n\\n\\n<Expires>\\n/<bucket>/<key>
    """
    if not config.get("ak") or not config.get("sk"):
        raise OssConfigError(
            "缺少 OSS AccessKey（LOVE_OSS_ACCESS_KEY_ID / LOVE_OSS_ACCESS_KEY_SECRET）。"
        )
    if not isinstance(key, str) or not key.strip():
        raise ValueError("key 不能为空。")
    key = key.lstrip("/")
    try:
        expires_delta = int(expires_seconds)
    except (TypeError, ValueError) as exc:
        raise ValueError("expires_seconds 必须是正整数秒数。") from exc
    if expires_delta <= 0:
        raise ValueError("expires_seconds 必须大于 0。")

    _scheme, host, bucket, path_style = _url_parts(config)
    # 阿里云 OSS HTTP 预签名会返回 403，预签名 URL 一律使用 HTTPS。
    scheme = "https"
    if path_style:
        base = f"{scheme}://{host}/{quote(bucket, safe='')}"
    elif host.split(".")[0].lower() == bucket.lower():
        base = f"{scheme}://{host}"
    else:
        base = f"{scheme}://{bucket}.{host}"
    expires = int(time.time()) + expires_delta
    to_sign = f"GET\n\n\n{expires}\n/{bucket}/{key}"
    signature = _sign(config["sk"], to_sign)
    query = urlencode(
        {
            "OSSAccessKeyId": config["ak"],
            "Expires": str(expires),
            "Signature": signature,
        },
        quote_via=quote,
        safe="",
    )
    return f"{base}/{quote(key, safe='/')}?{query}"


def _request(
    config: dict,
    method: str,
    url: str,
    *,
    resource_key: str | None,
    data: bytes | None = None,
    content_type: str = "",
    timeout: float | None = None,
) -> bytes:
    date = formatdate(time.time(), usegmt=True)
    if resource_key is None:
        resource = f"/{config['bucket']}/"
    else:
        resource = f"/{config['bucket']}/{resource_key}"
    to_sign = f"{method}\n\n{content_type}\n{date}\n{resource}"
    auth = f"OSS {config['ak']}:{_sign(config['sk'], to_sign)}"
    headers = {"Date": date, "Authorization": auth}
    if content_type:
        headers["Content-Type"] = content_type
    req = Request(url, data=data, method=method, headers=headers)
    try:
        with urlopen(
            req, timeout=timeout if timeout is not None else config.get("timeout", DEFAULT_TIMEOUT)
        ) as response:
            return response.read()
    except HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", "replace")[:300]
        except Exception:
            body = ""
        raise OssError(f"OSS {method} 失败 {exc.code}：{body or exc.reason}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise OssError(f"连不上 OSS：{reason}") from exc


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def oss_list_objects(
    config: dict,
    prefix: str,
    *,
    max_keys: int = 1000,
    max_pages: int = 100,
    timeout: float | None = None,
) -> list[dict]:
    """ListObjects 列出 prefix 下全部对象，返回 [{key, last_modified, size}]。"""
    objects: list[dict] = []
    marker = ""
    for _ in range(max_pages):
        url = _list_url(config, prefix, marker=marker, max_keys=max_keys)
        body = _request(
            config, "GET", url, resource_key=None, timeout=timeout
        )
        try:
            root = ET.fromstring(body)
        except ET.ParseError as exc:
            raise OssError("OSS ListObjects 返回的 XML 无法解析。") from exc
        for elem in root.iter():
            if _local_name(elem.tag) != "Contents":
                continue
            values: dict[str, str] = {}
            for child in elem:
                values[_local_name(child.tag)] = (child.text or "").strip()
            key = values.get("Key", "")
            if not key:
                continue
            size = 0
            try:
                size = int(values.get("Size", "0") or 0)
            except ValueError:
                size = 0
            objects.append(
                {
                    "key": key,
                    "last_modified": values.get("LastModified", ""),
                    "size": size,
                    "etag": values.get("ETag", ""),
                }
            )
        is_truncated = False
        next_marker = ""
        for child in root:
            name = _local_name(child.tag)
            if name == "IsTruncated":
                is_truncated = (child.text or "").strip().lower() == "true"
            elif name == "NextMarker":
                next_marker = (child.text or "").strip()
        if not is_truncated:
            break
        if not next_marker:
            next_marker = objects[-1]["key"] if objects else ""
        if not next_marker or next_marker == marker:
            break
        marker = next_marker
    return objects


def oss_get_object(config: dict, key: str, *, timeout: float | None = None) -> bytes:
    url = _object_url(config, key)
    return _request(config, "GET", url, resource_key=key, timeout=timeout)


def oss_put_object(
    config: dict,
    key: str,
    data: bytes,
    content_type: str = "application/json",
    *,
    timeout: float | None = None,
) -> str:
    url = _object_url(config, key)
    _request(
        config,
        "PUT",
        url,
        resource_key=key,
        data=data,
        content_type=content_type,
        timeout=timeout,
    )
    return url


def oss_delete_object(
    config: dict, key: str, *, timeout: float | None = None
) -> None:
    """删除一个 OSS 对象（管理 API 删除信/合并页面后清理 outbox 页面）。"""
    url = _object_url(config, key)
    _request(config, "DELETE", url, resource_key=key, timeout=timeout)


def parse_inbox_payload(raw: bytes | str, device_id: str) -> dict:
    """校验 Flash inbox JSON，返回规范化后的消息字段。"""
    from render import (
        MAX_LONG_TEXT_CHARS,
        RenderError,
        normalize_label,
        normalize_title,
        validate_long_text,
    )

    if isinstance(raw, bytes):
        try:
            text_raw = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InboxPayloadError("JSON 不是合法 UTF-8") from exc
    else:
        text_raw = str(raw)
    try:
        item = json.loads(text_raw)
    except json.JSONDecodeError as exc:
        raise InboxPayloadError(f"JSON 解析失败：{exc.msg}") from exc
    if not isinstance(item, dict):
        raise InboxPayloadError("JSON 顶层应为对象")

    item_device = item.get("device")
    if item_device not in (None, "") and (
        not isinstance(item_device, str) or item_device != device_id
    ):
        raise InboxPayloadError("device 字段与当前设备不一致")

    source_id = item.get("id", "")
    if source_id is None:
        source_id = ""
    if not isinstance(source_id, str):
        raise InboxPayloadError("id 应为字符串")

    title_raw = item.get("title", "")
    if title_raw is None:
        title_raw = ""
    if not isinstance(title_raw, str):
        raise InboxPayloadError("title 应为字符串")
    try:
        title = normalize_title(title_raw)
    except RenderError as exc:
        raise InboxPayloadError(str(exc)) from exc

    text_value = item.get("text")
    if not isinstance(text_value, str):
        raise InboxPayloadError("缺少 text 或 text 不是字符串")
    try:
        text = validate_long_text(text_value)
    except RenderError as exc:
        raise InboxPayloadError(str(exc)) from exc
    if len(text) > MAX_LONG_TEXT_CHARS:
        raise InboxPayloadError(f"正文超过 {MAX_LONG_TEXT_CHARS} 字")

    label_raw = item.get("from_label")
    if label_raw is not None and not isinstance(label_raw, str):
        raise InboxPayloadError("from_label 应为字符串")
    from_label = normalize_label(label_raw or "自己", "自己")

    kind_raw = item.get("kind", "note")
    if kind_raw is None or kind_raw == "":
        kind = "note"
    elif not isinstance(kind_raw, str):
        raise InboxPayloadError("kind 应为字符串")
    else:
        kind = kind_raw.strip() or "note"
        if len(kind) > 32:
            raise InboxPayloadError("kind 过长")

    created = item.get("created")
    if created is not None:
        if isinstance(created, bool) or not isinstance(created, (int, float)):
            raise InboxPayloadError("created 应为毫秒时间戳数字")

    return {
        "id": source_id,
        "device": device_id,
        "title": title,
        "from_label": from_label,
        "text": text,
        "kind": kind,
        "created": created,
    }


def sync_device_inbox(
    data_dir: str | Path,
    device_id: str,
    *,
    config: dict | None = None,
    dry_run: bool = False,
    logger: logging.Logger | None = None,
    timeout: float | None = None,
    acquire_lock: bool = True,
) -> dict:
    """同步一个设备的 OSS inbox 到本地消息队列（按 oss key 幂等去重）。"""
    log = logger or LOGGER
    config = config or load_config()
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
        return _sync_device_inbox_locked(
            directory,
            device_id,
            config=config,
            dry_run=dry_run,
            logger=log,
            timeout=timeout,
        )


def _sync_device_inbox_locked(
    directory: Path,
    device_id: str,
    *,
    config: dict,
    dry_run: bool,
    logger: logging.Logger,
    timeout: float | None,
) -> dict:
    from app import _connect, init_db, store_rendered_pages, utc_now
    from render import MAX_TEXT_CHARS, layout_long_pages, RenderError, FontError

    log = logger
    init_db(directory)
    db_path = directory / "love.sqlite3"
    images_dir = directory / "images"
    prefix = inbox_prefix(config, device_id)

    conn = _connect(db_path)
    try:
        device_row = conn.execute(
            "SELECT 1 FROM devices WHERE id = ?", (device_id,)
        ).fetchone()
        if device_row is None:
            raise ValueError(f"设备 {device_id} 不存在；请先用 app.py 创建设备。")

        objects = oss_list_objects(config, prefix, timeout=timeout)
        objects.sort(
            key=lambda item: (item.get("last_modified") or "", item.get("key") or "")
        )
        imported_keys = {
            row[0] for row in conn.execute("SELECT oss_key FROM oss_imports")
        }
        summary = {
            "enabled": True,
            "dry_run": dry_run,
            "device_id": device_id,
            "inbox_prefix": prefix,
            "listed": len(objects),
            "imported": 0,
            "already_imported": 0,
            "skipped": 0,
            "pages": 0,
            "items": [],
            "would_import": [],
            "skipped_items": [],
        }

        for obj in objects:
            key = obj["key"]
            if not key.lower().endswith(".json"):
                summary["skipped"] += 1
                summary["skipped_items"].append({"key": key, "error": "非 .json 对象"})
                log.warning("OSS inbox 跳过非 JSON 对象：%s", key)
                continue
            if key in imported_keys:
                summary["already_imported"] += 1
                continue
            try:
                raw = oss_get_object(config, key, timeout=timeout)
            except Exception as exc:
                summary["skipped"] += 1
                summary["skipped_items"].append({"key": key, "error": str(exc)})
                log.warning("OSS inbox 读取失败，跳过 %s：%s", key, exc)
                continue
            try:
                payload = parse_inbox_payload(raw, device_id)
            except Exception as exc:
                summary["skipped"] += 1
                summary["skipped_items"].append({"key": key, "error": str(exc)})
                log.warning("OSS inbox 跳过坏对象 %s：%s", key, exc)
                continue

            if dry_run:
                if len(payload["text"]) <= MAX_TEXT_CHARS:
                    pages_count = 1
                else:
                    pages_count = len(
                        layout_long_pages(
                            payload["text"], payload["from_label"], payload["title"]
                        )
                    )
                summary["would_import"].append(
                    {
                        "key": key,
                        "id": payload["id"],
                        "title": payload["title"],
                        "from_label": payload["from_label"],
                        "kind": payload["kind"],
                        "chars": len(payload["text"]),
                        "pages": pages_count,
                    }
                )
                continue

            written: list[Path] = []
            try:
                from app import render_text_pages

                rendered = render_text_pages(
                    payload["text"], payload["from_label"], payload["title"]
                )
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute(
                    "SELECT 1 FROM oss_imports WHERE oss_key = ?", (key,)
                ).fetchone():
                    conn.rollback()
                    imported_keys.add(key)
                    summary["already_imported"] += 1
                    continue
                result = store_rendered_pages(
                    conn,
                    images_dir,
                    device_id=device_id,
                    invite_token=None,
                    rendered=rendered,
                    label=payload["from_label"],
                    title=payload["title"],
                    kind=payload["kind"],
                    loop=0,
                    commit=False,
                    written_paths=written,
                    full_text=payload["text"],
                )
                conn.execute(
                    """
                    INSERT INTO oss_imports
                        (oss_key, device_id, source_id, message_ids, page_count, imported_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        key,
                        device_id,
                        payload["id"],
                        json.dumps(result["message_ids"], ensure_ascii=False),
                        result["page_count"],
                        utc_now(),
                    ),
                )
                conn.commit()
            except (RenderError, FontError, OSError, sqlite3.Error, ValueError) as exc:
                conn.rollback()
                for path in written:
                    path.unlink(missing_ok=True)
                summary["skipped"] += 1
                summary["skipped_items"].append({"key": key, "error": str(exc)})
                log.warning("OSS inbox 导入失败，跳过 %s：%s", key, exc)
                continue
            except Exception as exc:
                conn.rollback()
                for path in written:
                    path.unlink(missing_ok=True)
                summary["skipped"] += 1
                summary["skipped_items"].append({"key": key, "error": str(exc)})
                log.warning("OSS inbox 导入失败，跳过 %s：%s", key, exc)
                continue

            imported_keys.add(key)
            summary["imported"] += 1
            summary["pages"] += len(rendered)
            summary["items"].append(
                {
                    "key": key,
                    "id": payload["id"],
                    "title": payload["title"],
                    "from_label": payload["from_label"],
                    "kind": payload["kind"],
                    "pages": len(rendered),
                    "message_ids": result["message_ids"],
                }
            )
            log.info(
                "OSS inbox 已入队 %s（%s 页，来自 · %s）",
                key,
                len(rendered),
                payload["from_label"],
            )
        return summary
    finally:
        conn.close()


def sync_device_inbox_if_configured(
    data_dir: str | Path,
    device_id: str,
    *,
    logger: logging.Logger | None = None,
    timeout: float | None = None,
    acquire_lock: bool = True,
) -> dict | None:
    """仅在 OSS 配置齐全时同步；未配置返回 None（供 /next 自动调用）。"""
    config = load_config()
    if not config.get("configured"):
        return None
    return sync_device_inbox(
        data_dir,
        device_id,
        config=config,
        logger=logger,
        timeout=timeout,
        acquire_lock=acquire_lock,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="从 OSS 收件箱同步 Flash 笔记到 K8902 设备消息队列"
    )
    parser.add_argument("--device", required=True, help="设备 IMEI / device_id")
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("LOVE_DATA_DIR"),
        help="数据目录（默认 k8902/server/data 或环境变量 LOVE_DATA_DIR）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只列出并校验，不入队/不写库")
    parser.add_argument("--env-file", default=None, help="指定 .env / oss.env 文件路径")
    parser.add_argument("--ak")
    parser.add_argument("--sk")
    parser.add_argument("--bucket")
    parser.add_argument("--endpoint")
    parser.add_argument("--prefix", help="覆盖 OSS prefix（默认 flash）")
    args = parser.parse_args(argv)

    overrides = {
        "ak": args.ak,
        "sk": args.sk,
        "bucket": args.bucket,
        "endpoint": args.endpoint,
        "prefix": args.prefix,
    }
    try:
        config = load_config(overrides=overrides, env_file=args.env_file)
        from app import data_dir_from_env_or_arg

        data_dir = data_dir_from_env_or_arg(args.data_dir)
        summary = sync_device_inbox(
            data_dir, args.device, config=config, dry_run=args.dry_run
        )
    except (OssError, ValueError, OSError, sqlite3.Error) as exc:
        print(f"同步失败：{exc}", file=sys.stderr)
        return 1

    mode = "检查（dry-run，不写库）" if summary["dry_run"] else "同步"
    print(f"OSS inbox {mode}：设备 {summary['device_id']}")
    print(f"  inbox prefix: {summary['inbox_prefix']}")
    if summary["dry_run"]:
        pending_pages = sum(item.get("pages", 0) for item in summary["would_import"])
        print(
            f"  列出对象 {summary['listed']}，已导入跳过 {summary['already_imported']}，"
            f"待入队 {len(summary['would_import'])} 条 / {pending_pages} 页，"
            f"坏对象跳过 {summary['skipped']}"
        )
    else:
        print(
            f"  列出对象 {summary['listed']}，已导入跳过 {summary['already_imported']}，"
            f"新入队 {summary['imported']} 条 / {summary['pages']} 页，"
            f"坏对象跳过 {summary['skipped']}"
        )
    entries = summary["would_import"] if summary["dry_run"] else summary["items"]
    for item in entries:
        title = item.get("title") or "（无标题）"
        print(
            f"  - {item['key']} -> {title} · {item.get('pages', 0)} 页"
            f"（来自 · {item.get('from_label', '')}，kind={item.get('kind', '')}）"
        )
    if summary["skipped_items"]:
        print("  跳过的坏对象：")
        for item in summary["skipped_items"]:
            print(f"  - {item['key']}：{item['error']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
