#!/usr/bin/env python3
"""本机轮询守护进程：OSS inbox 同步入队 -> 本机渲染 -> 发布到 OSS outbox。

不监听任何公网端口，只在本机运行：
    1. sync_device_inbox() 把 Flash 推来的 OSS inbox JSON 渲染入队（需要 OSS 配置）；
    2. publish_device() 把 DB 中 loop 队列与普通来信发布为 outbox/pages/*.bin + manifest.json。

用法：
    python3 love_local_daemon.py --device <imei> [--data-dir <dir>] [--once]
    python3 love_local_daemon.py --device <imei> --interval 30

同一数据目录同时只允许运行一个实例（锁文件 <data-dir>/love_local_daemon.lock）；
每轮 sync+publish 还持有 <data-dir>/love_publish.lock，避免与管理 API 并发写 manifest。
OSS 未配置或请求失败时不会崩溃，打印错误后等待下一轮重试。
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from app import data_dir_from_env_or_arg  # noqa: E402
from oss_inbox import (  # noqa: E402
    load_config,
    sync_device_inbox,
)
from publish_lock import publish_lock  # noqa: E402
from publish_oss import (  # noqa: E402
    DEFAULT_EXPIRES_DAYS,
    MAX_QUEUE_LETTERS,
    publish_device,
)

LOGGER = logging.getLogger("love.daemon")
LOCK_NAME = "love_local_daemon.lock"


def _acquire_lock(lock_path: Path):
    """用 flock 获取非阻塞排他锁；失败返回 None。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+", encoding="utf-8")
    try:
        import fcntl

        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            return None
    except Exception:
        handle.close()
        raise
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()) + "\n")
    handle.flush()
    return handle


def _release_lock(handle) -> None:
    if handle is None:
        return
    try:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        handle.close()
    except Exception:
        pass


def run_once(
    data_dir: str | Path,
    device_id: str,
    *,
    config: dict | None = None,
    prefix: str | None = None,
    env_file: str | None = None,
    expires_days: int = DEFAULT_EXPIRES_DAYS,
    max_letters: int = MAX_QUEUE_LETTERS,
    include_loop: bool = False,
    logger: logging.Logger | None = None,
) -> dict:
    """执行一轮 sync -> publish，返回结果摘要（不抛出 OSS 异常）。"""
    log = logger or LOGGER
    result: dict = {
        "ok": False,
        "configured": False,
        "synced": None,
        "published": None,
        "errors": [],
    }
    if config is None:
        overrides = {"prefix": prefix} if prefix is not None else None
        config = load_config(overrides=overrides, env_file=env_file)
    elif prefix is not None:
        config = dict(config)
        config["prefix"] = prefix.strip().strip("/") or config.get("prefix", "flash")
    result["configured"] = bool(config.get("configured"))
    if not result["configured"]:
        result["errors"].append(
            "OSS 未配置："
            + "、".join(config.get("missing", []))
            + "（可设置 LOVE_OSS_* / FLASH_OSS_* 或 .env / ~/.config/flash/oss.env）"
        )
        return result

    directory = Path(data_dir).expanduser().resolve()
    try:
        with publish_lock(directory):
            try:
                result["synced"] = sync_device_inbox(
                    directory,
                    device_id,
                    config=config,
                    logger=log,
                    acquire_lock=False,
                )
            except Exception as exc:
                result["errors"].append(f"inbox sync 失败：{exc}")
                return result

            try:
                result["published"] = publish_device(
                    directory,
                    device_id,
                    config=config,
                    expires_days=expires_days,
                    max_letters=max_letters,
                    include_loop=include_loop,
                    logger=log,
                    acquire_lock=False,
                )
            except Exception as exc:
                result["errors"].append(f"outbox publish 失败：{exc}")
                return result
    except TimeoutError as exc:
        result["errors"].append(f"等待发布锁失败：{exc}")
        return result

    result["ok"] = not result["errors"]
    return result


def _print_result(result: dict) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    synced = result.get("synced")
    published = result.get("published")
    if synced:
        print(
            f"[{stamp}] OSS inbox: listed={synced.get('listed', 0)} "
            f"imported={synced.get('imported', 0)} "
            f"already={synced.get('already_imported', 0)} "
            f"skipped={synced.get('skipped', 0)} pages={synced.get('pages', 0)}"
        )
    if published:
        print(
            f"[{stamp}] OSS outbox: loop={published.get('loop_pages', 0)}页 "
            f"inbox={published.get('inbox_pages', 0)}页 "
            f"pages_uploaded={published.get('pages_uploaded', 0)}"
        )
        print(f"MANIFEST_URL={published.get('manifest_url', '')}")
    for error in result.get("errors", []):
        print(f"[{stamp}] 错误：{error}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="本机轮询：OSS inbox 同步 -> 渲染入队 -> 发布 OSS outbox（无需公网端口）"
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
        help="预签名 URL 有效期天数（默认 3650 天）",
    )
    parser.add_argument(
        "--max-letters",
        type=int,
        default=MAX_QUEUE_LETTERS,
        help="manifest.inbox 本次发布最多保留 N 封新信（默认 10；不改变持久队列成员）",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=30.0,
        help="轮询间隔秒数（默认 30）",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="只执行一轮 sync -> publish 后退出（适合 cron/测试）",
    )
    parser.add_argument(
        "--include-loop",
        action="store_true",
        help="可选：把 DB 中 loop=1 的历史循环信也发布到 manifest.loop（默认不发布，只推新信）",
    )
    args = parser.parse_args(argv)
    if args.interval <= 0:
        parser.error("--interval 必须大于 0")
    if args.expires_days <= 0:
        parser.error("--expires-days 必须大于 0")
    if args.max_letters <= 0:
        parser.error("--max-letters 必须大于 0")

    directory = data_dir_from_env_or_arg(args.data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    lock_handle = _acquire_lock(directory / LOCK_NAME)
    if lock_handle is None:
        print(
            f"已有 love_local_daemon 实例在运行（锁文件 {directory / LOCK_NAME}），本次退出。",
            file=sys.stderr,
        )
        return 1
    try:
        logging.basicConfig(level=logging.WARNING)
        while True:
            started = time.time()
            try:
                result = run_once(
                    directory,
                    args.device,
                    prefix=args.prefix,
                    env_file=args.env_file,
                    expires_days=args.expires_days,
                    max_letters=args.max_letters,
                    include_loop=args.include_loop,
                )
            except Exception as exc:  # 守护进程不因单轮异常退出
                result = {
                    "ok": False,
                    "configured": False,
                    "synced": None,
                    "published": None,
                    "errors": [f"未预期异常：{exc}"],
                }
            _print_result(result)
            if args.once:
                return 0 if result.get("ok") else 1
            elapsed = time.time() - started
            time.sleep(max(0.1, args.interval - elapsed))
    except KeyboardInterrupt:
        print("已停止。", file=sys.stderr)
        return 0
    finally:
        _release_lock(lock_handle)


if __name__ == "__main__":
    raise SystemExit(main())
