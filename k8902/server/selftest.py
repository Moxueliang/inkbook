#!/usr/bin/env python3
"""自检脚本：验证 render.py 的点阵输出与 app.py 的发信→取信→ack 全链路。

用法：
    python3 selftest.py                 # 只自检，不写仓库文件
    python3 selftest.py --write-samples # 顺便生成 preview/*.png 与 firmware/res/default_love.bin
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import tempfile
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent
K8902_DIR = SERVER_DIR.parent
PREVIEW_DIR = K8902_DIR / "preview"
DEFAULT_BIN_PATH = K8902_DIR / "firmware" / "res" / "default_love.bin"

sys.path.insert(0, str(SERVER_DIR))

from app import create_app  # noqa: E402
from render import (  # noqa: E402
    BUFFER_HEIGHT,
    BUFFER_WIDTH,
    DESIGN_HEIGHT,
    DESIGN_WIDTH,
    FRAME_BYTES,
    MAX_TEXT_CHARS,
    RenderError,
    frame_to_pixels,
    image_to_frame,
    render_message,
    save_preview,
    validate_frame,
)

SAMPLE_MESSAGES = [
    {
        "file": "sample_baobei.png",
        "text": "记得喝水，今天也要好好吃饭。",
        "from_label": "宝贝",
    },
    {
        "file": "sample_daughter.png",
        "text": "今天也要开心，不用当最厉害的人。",
        "from_label": "女儿",
    },
    {
        "file": "sample_self.png",
        "text": "改变永远都不晚",
        "from_label": "自己",
    },
    {
        "file": "sample_drift.png",
        "text": "你攒的是选择权，不是焦虑。",
        "from_label": "漂流瓶",
    },
    {
        "file": "sample_default.png",
        "text": "有些话，正在路上。",
        "from_label": "爱你的人",
        "is_default": True,
    },
]


def _bbox_for_index(image, index: int) -> tuple[int, int, int, int] | None:
    pixels = image.tobytes()
    width, height = image.size
    min_x, min_y = width, height
    max_x, max_y = -1, -1
    for y in range(height):
        row = y * width
        for x in range(width):
            if pixels[row + x] == index:
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
    if max_x < 0:
        return None
    return min_x, min_y, max_x, max_y


def check_render(write_samples: bool) -> list[str]:
    notes: list[str] = []
    for sample in SAMPLE_MESSAGES:
        text = sample["text"]
        label = sample["from_label"]
        frame, image = render_message(text, label)
        if len(frame) != FRAME_BYTES:
            raise AssertionError(f"帧长度不是 {FRAME_BYTES}: {len(frame)}")
        if image.size != (DESIGN_WIDTH, DESIGN_HEIGHT):
            raise AssertionError(f"预览图尺寸不对: {image.size}")
        if image.mode != "P":
            raise AssertionError(f"预览图应为 P 模式索引图: {image.mode}")
        stats = validate_frame(frame)
        if stats["bytes"] != 172800:
            raise AssertionError("validate_frame 字节数不对")
        if stats["index_counts"][0] == 0:
            raise AssertionError(f"样例没有黑色正文像素：{text}")
        # 验证版面没有贴边/溢出
        bbox = _bbox_for_index(image, 0)
        assert bbox is not None
        min_x, min_y, max_x, max_y = bbox
        if min_x < 30 or max_x > DESIGN_WIDTH - 30 or min_y < 40 or max_y > DESIGN_HEIGHT - 30:
            raise AssertionError(f"文字/页脚超出安全边距：{bbox} ({text})")
        # 顶部/正文/底部都有文字
        if not (60 <= min_y <= 100):
            raise AssertionError(f"顶部来源标签位置异常：min_y={min_y}")
        if not (max_y >= 620):
            raise AssertionError(f"底部 site 标签位置异常：max_y={max_y}")

        if write_samples:
            save_preview(image, PREVIEW_DIR / sample["file"])
            if sample.get("is_default"):
                DEFAULT_BIN_PATH.parent.mkdir(parents=True, exist_ok=True)
                DEFAULT_BIN_PATH.write_bytes(frame)
        notes.append(f"{sample['file']}: {stats['index_counts']}")

    # 边界长度、多行
    for text in ("好", "爱" * MAX_TEXT_CHARS, "第一行\n第二行", "  前后空格  "):
        frame, _ = render_message(text, "宝贝")
        validate_frame(frame)

    # 空消息 / 超长礼貌拒绝
    for bad in ("", "   \n\t ", "爱" * (MAX_TEXT_CHARS + 1)):
        try:
            render_message(bad, "宝贝")
        except RenderError:
            pass
        else:
            raise AssertionError(f"非法正文未被拒绝：{bad!r}")

    # 旋转 270 与低半字节优先也能生成合法帧
    _frame, image = render_message("方向测试", "宝贝")
    frame_90 = image_to_frame(image, rotation=90, nibble_order="high_first")
    frame_270 = image_to_frame(image, rotation=270, nibble_order="high_first")
    validate_frame(frame_90)
    validate_frame(frame_270)
    if frame_90 == frame_270:
        raise AssertionError("90° 与 270° 旋转结果不应完全相同")
    frame_low = image_to_frame(image, rotation=90, nibble_order="low_first")
    validate_frame(frame_low)
    if frame_to_pixels(frame_low, "low_first") != frame_to_pixels(frame_90, "high_first"):
        raise AssertionError("low_first 打包/解包与 high_first 不一致")
    if validate_frame(frame_low)["bytes"] != 172800:
        raise AssertionError("low_first 帧长度不对")

    # 非法旋转参数应报错
    try:
        image_to_frame(image, rotation=45)
    except RenderError:
        pass
    else:
        raise AssertionError("非法旋转角度未被拦截")

    # 确认默认帧可写入且长度正确
    if write_samples:
        if not DEFAULT_BIN_PATH.is_file() or DEFAULT_BIN_PATH.stat().st_size != FRAME_BYTES:
            raise AssertionError(f"默认底部图未正确写入：{DEFAULT_BIN_PATH}")
    notes.append(f"默认帧 -> {DEFAULT_BIN_PATH} ({DEFAULT_BIN_PATH.stat().st_size if DEFAULT_BIN_PATH.is_file() else '未生成'})")
    return notes


def check_api() -> list[str]:
    notes: list[str] = []
    with tempfile.TemporaryDirectory(prefix="love-selftest-") as tmp:
        app = create_app(tmp)
        seed = app.config.get("SEED_INFO")
        if not seed:
            raise AssertionError("空数据库没有自动生成示例设备与邀请码")
        device_id = seed["device_id"]
        token = seed["device_token"]
        invite = seed["invite_token"]
        auth = {"Authorization": f"Bearer {token}"}
        client = app.test_client()

        # 首页 / 投递页
        resp = client.get("/")
        assert resp.status_code == 200
        resp = client.get(f"/send/{invite}")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "写一封来自爱的信" in html and "来自 · 宝贝" in html, "投信页缺少标题或默认来源"
        assert client.get("/send/not-a-real-invite").status_code == 404
        notes.append("投信页 GET 200 / 无效链接 404")

        # 无消息时 204
        resp = client.get(f"/api/v1/devices/{device_id}/next", headers=auth)
        assert resp.status_code == 204, resp.status_code
        assert resp.headers.get("Cache-Control") == "no-store"

        # 未授权
        assert client.get(f"/api/v1/devices/{device_id}/next").status_code == 401
        assert (
            client.get(
                f"/api/v1/devices/{device_id}/next",
                headers={"Authorization": "Bearer wrong-token"},
            ).status_code
            == 401
        )

        # 坏输入：空、超长、敏感词、链接、超长标签、坏邀请码
        bad_cases = [
            ({}, 400),
            ({"text": "   "}, 400),
            ({"text": "爱" * (MAX_TEXT_CHARS + 1)}, 400),
            ({"text": "加我微信聊"}, 400),
            ({"text": "看看 https://example.com"}, 400),
            ({"text": "记得喝水", "from_label": "很" * 13}, 400),
        ]
        for payload, status in bad_cases:
            resp = client.post(f"/api/v1/invites/{invite}/messages", json=payload)
            assert resp.status_code == status, (payload, resp.status_code, resp.get_json())
            assert resp.get_json().get("error"), "错误响应应包含中文提示"
        assert (
            client.post("/api/v1/invites/nope/messages", json={"text": "你好"}).status_code
            == 404
        )

        # 正常发信 1（JSON）
        text1 = "记得喝水，今天也要好好吃饭。"
        resp = client.post(
            f"/api/v1/invites/{invite}/messages",
            json={"text": text1, "from_label": "宝贝"},
        )
        assert resp.status_code == 201, resp.get_json()
        msg1 = resp.get_json()
        assert msg1["message_id"].startswith("msg_")
        assert msg1["image_bytes"] == FRAME_BYTES
        assert msg1["text"] == text1 and msg1["from_label"] == "宝贝"

        # 正常发信 2（form 表单）
        text2 = "今天也要开心"
        resp = client.post(
            f"/api/v1/invites/{invite}/messages",
            data={"text": text2, "from_label": "自己"},
        )
        assert resp.status_code == 201, resp.get_json()
        msg2 = resp.get_json()
        assert msg2["text"] == text2 and msg2["from_label"] == "自己"
        notes.append("发信校验 + JSON/表单投递成功")

        # 设备取信：先取到第一条；未 ack 前重复取仍是同一条
        resp = client.get(f"/api/v1/devices/{device_id}/next", headers=auth)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        body = resp.get_json()
        assert body["message_id"] == msg1["message_id"]
        assert body["image_url"] == f"/api/v1/images/{msg1['message_id']}.bin"
        assert body["image_bytes"] == FRAME_BYTES

        resp = client.get(f"/api/v1/devices/{device_id}/next", headers=auth)
        assert resp.status_code == 200 and resp.get_json()["message_id"] == msg1["message_id"]

        # 下载点阵：无令牌/错令牌 401；正确令牌 200 且 172800 字节
        image_url = body["image_url"]
        assert client.get(image_url).status_code == 401
        assert client.get(image_url, headers={"Authorization": "Bearer wrong"}).status_code == 401
        resp = client.get(image_url, headers=auth)
        assert resp.status_code == 200
        frame1 = resp.get_data()
        assert len(frame1) == FRAME_BYTES
        validate_frame(frame1)
        assert resp.headers.get("Cache-Control") == "no-store"

        # 不存在的消息 404
        assert client.get("/api/v1/images/msg_missing.bin", headers=auth).status_code == 404

        # ack 鉴权与成功
        ack_url = f"/api/v1/devices/{device_id}/messages/{msg1['message_id']}/ack"
        assert client.post(ack_url).status_code == 401
        resp = client.post(ack_url, headers=auth, json={"shown_seconds": 30})
        assert resp.status_code == 200, resp.get_json()
        assert resp.get_json()["status"] == "acked"
        # 幂等
        resp = client.post(ack_url, headers=auth, json={})
        assert resp.status_code == 200 and resp.get_json().get("already_acked") is True

        # 取到第二条并 ack，之后 204
        resp = client.get(f"/api/v1/devices/{device_id}/next", headers=auth)
        assert resp.status_code == 200 and resp.get_json()["message_id"] == msg2["message_id"]
        resp = client.get(resp.get_json()["image_url"], headers=auth)
        assert resp.status_code == 200 and len(resp.get_data()) == FRAME_BYTES
        resp = client.post(
            f"/api/v1/devices/{device_id}/messages/{msg2['message_id']}/ack",
            headers=auth,
            json={"shown_at": "2026-12-17T08:00:00Z", "shown_seconds": 30},
        )
        assert resp.status_code == 200
        resp = client.get(f"/api/v1/devices/{device_id}/next", headers=auth)
        assert resp.status_code == 204

        # 检查落盘：SQLite 状态与 images 目录
        db_path = Path(tmp) / "love.sqlite3"
        conn = sqlite3.connect(str(db_path))
        rows = conn.execute("SELECT id, status FROM messages ORDER BY created_at, rowid").fetchall()
        conn.close()
        assert len(rows) == 2 and all(status == "acked" for _id, status in rows)
        for msg_id in (msg1["message_id"], msg2["message_id"]):
            assert (Path(tmp) / "images" / f"{msg_id}.bin").stat().st_size == FRAME_BYTES

        notes.append("设备 next/204 -> 下载点阵 -> ack -> 下一封 -> 204 全链路通过")
        notes.append("数据库与点阵落盘状态校验通过")
    return notes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="来自爱的信 K8902 服务端自检")
    parser.add_argument(
        "--write-samples",
        action="store_true",
        help="生成 k8902/preview/*.png 与 k8902/firmware/res/default_love.bin",
    )
    args = parser.parse_args(argv)
    try:
        render_notes = check_render(args.write_samples)
        api_notes = check_api()
    except (AssertionError, RenderError, OSError, sqlite3.Error) as exc:
        print(f"自检失败：{exc}", file=sys.stderr)
        return 1
    print("渲染自检通过：")
    for line in render_notes:
        print(f"  - {line}")
    print("服务端自检通过：")
    for line in api_notes:
        print(f"  - {line}")
    print(f"全部通过：帧大小 {FRAME_BYTES} 字节；缓冲区 {BUFFER_WIDTH}×{BUFFER_HEIGHT}。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
