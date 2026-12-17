#!/usr/bin/env python3
"""自检脚本：验证新版排版/渲染输出、外壳效果图与 app.py 的发信→取信→ack 全链路。

用法：
    python3 selftest.py                 # 只自检，不写仓库文件
    python3 selftest.py --write-samples # 生成 preview/*.png、preview/with-shell/*.png、
                                        # preview/hero_shell.png 与 firmware/res/default_love.bin
    python3 selftest.py --write-samples --shell-base /path/to/shell-base.webp
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageChops

SERVER_DIR = Path(__file__).resolve().parent
K8902_DIR = SERVER_DIR.parent
PREVIEW_DIR = K8902_DIR / "preview"
WITH_SHELL_DIR = PREVIEW_DIR / "with-shell"
HERO_SHELL_PATH = PREVIEW_DIR / "hero_shell.png"
DEFAULT_BIN_PATH = K8902_DIR / "firmware" / "res" / "default_love.bin"
DEFAULT_SHELL_BASE = Path("/home/paul/.orca/bots/bot-2/tmp-shell-base.webp")

# 官方外壳底图（2272×650）上的屏幕矩形与裁切区域
SHELL_SIZE = (2272, 650)
SCREEN_BOX = (1449, 139, 1717, 481)  # 268×342
HERO_CROP = (1280, 0, 2240, 650)
WITH_SHELL_CROP = (1360, 40, 1790, 610)

sys.path.insert(0, str(SERVER_DIR))

from app import create_app  # noqa: E402
import render as render_module  # noqa: E402
from render import (  # noqa: E402
    BODY_MAX_LINES,
    BODY_MAX_WIDTH,
    BUFFER_HEIGHT,
    BUFFER_WIDTH,
    CLOSING_PUNCT,
    COLOR_INDEX,
    DESIGN_HEIGHT,
    DESIGN_WIDTH,
    FRAME_BYTES,
    FontError,
    MAX_TEXT_CHARS,
    PALETTE_RGB,
    RenderError,
    font_info,
    frame_to_pixels,
    image_to_frame,
    layout_body,
    quantize_image,
    render_message,
    save_preview,
    validate_frame,
)

SAMPLE_MESSAGES = [
    {
        "file": "sample_baobei.png",
        "text": "记得喝水，今天也要好好吃饭。",
        "from_label": "宝贝",
        "lines": ["记得喝水，", "今天也要好好吃饭。"],
    },
    {
        "file": "sample_daughter.png",
        "text": "今天也要开心，不用当最厉害的人。",
        "from_label": "女儿",
        "lines": ["今天也要开心，", "不用当最厉害的人。"],
    },
    {
        "file": "sample_self.png",
        "text": "改变永远都不晚",
        "from_label": "自己",
        "lines": ["改变永远都不晚"],
    },
    {
        "file": "sample_drift.png",
        "text": "你攒的是选择权，不是焦虑。",
        "from_label": "漂流瓶",
        "lines": ["你攒的是选择权，", "不是焦虑。"],
    },
    {
        "file": "sample_default.png",
        "text": "有些话，正在路上。",
        "from_label": "爱你的人",
        "lines": ["有些话，", "正在路上。"],
        "is_default": True,
    },
]


def _ink_bbox(image: Image.Image, box: tuple[int, int, int, int], threshold: int = 18):
    """返回指定区域内与纸白背景差异明显的像素外接矩形 (left, top, right, bottom)。"""
    region = image.crop(box)
    background = Image.new("RGB", region.size, PALETTE_RGB[COLOR_INDEX["white"]])
    diff = ImageChops.difference(region, background).convert("L")
    mask = diff.point(lambda value: 255 if value > threshold else 0)
    bbox = mask.getbbox()
    if bbox is None:
        return None
    return (
        bbox[0] + box[0],
        bbox[1] + box[1],
        bbox[2] + box[0],
        bbox[3] + box[1],
    )


def compose_shell(base_image: Image.Image, preview_image: Image.Image) -> Image.Image:
    """把 480×720 样张按比例缩放居中放进外壳屏幕区域，背景填满不拉伸。"""
    if base_image.size != SHELL_SIZE:
        raise AssertionError(f"外壳底图尺寸应为 {SHELL_SIZE}，实际为 {base_image.size}")
    left, top, right, bottom = SCREEN_BOX
    screen_w, screen_h = right - left, bottom - top  # 268×342
    sample = preview_image.convert("RGB")
    if sample.size != (DESIGN_WIDTH, DESIGN_HEIGHT):
        raise AssertionError(f"样张尺寸不对：{sample.size}")
    background = sample.getpixel((0, 0))  # 样张角落背景色
    screen = Image.new("RGB", (screen_w, screen_h), background)
    scale = min(screen_w / sample.width, screen_h / sample.height)
    new_w = max(1, round(sample.width * scale))
    new_h = max(1, round(sample.height * scale))
    scaled = sample.resize((new_w, new_h), Image.Resampling.LANCZOS)
    offset_x = (screen_w - new_w) // 2
    offset_y = (screen_h - new_h) // 2
    screen.paste(scaled, (offset_x, offset_y))
    result = base_image.convert("RGB").copy()
    result.paste(screen, (left, top))
    return result


def _validate_smooth_preview(image: Image.Image, label: str) -> None:
    if image.size != (DESIGN_WIDTH, DESIGN_HEIGHT):
        raise AssertionError(f"预览图尺寸不对：{image.size}")
    if image.mode != "RGB":
        raise AssertionError(f"预览图应为平滑 RGB 图：{image.mode}")
    colors = image.getcolors(maxcolors=1_000_000)
    if colors is None or len(colors) < 120:
        raise AssertionError(f"预览图缺少抗锯齿层次（颜色数过少）：{len(colors or [])} ({label})")

    overall = _ink_bbox(image, (0, 0, DESIGN_WIDTH, DESIGN_HEIGHT))
    if overall is None:
        raise AssertionError(f"预览图完全空白：{label}")
    min_x, min_y, max_x, max_y = overall
    if min_x < 25 or max_x > DESIGN_WIDTH - 25 or min_y < 45 or max_y > DESIGN_HEIGHT - 25:
        raise AssertionError(f"内容超出安全边距：{overall} ({label})")

    header = _ink_bbox(image, (0, 0, DESIGN_WIDTH, 135))
    body = _ink_bbox(image, (0, 140, DESIGN_WIDTH, 632))
    footer = _ink_bbox(image, (0, 632, DESIGN_WIDTH, DESIGN_HEIGHT))
    if header is None or body is None or footer is None:
        raise AssertionError(f"页眉/正文/页脚缺失：{label}")
    if not (55 <= header[1] <= 80 and header[3] <= 125):
        raise AssertionError(f"页眉位置异常：{header} ({label})")
    if not (140 <= body[1] and body[3] <= 632):
        raise AssertionError(f"正文越界：{body} ({label})")
    if body[0] < 35 or body[2] > DESIGN_WIDTH - 35:
        raise AssertionError(f"正文左右边距过小：{body} ({label})")
    if not (645 <= footer[1] and footer[3] <= 700):
        raise AssertionError(f"页脚位置异常：{footer} ({label})")
    if not (header[3] < body[1] and body[3] < footer[1]):
        raise AssertionError(f"页眉/正文/页脚重叠：{header} {body} {footer}")


def _validate_quantized_colors(image: Image.Image, label: str) -> None:
    indexed = quantize_image(image)
    pixels = indexed.tobytes()
    width = DESIGN_WIDTH

    def count_in_band(index: int, y0: int, y1: int) -> int:
        total = 0
        for y in range(y0, y1):
            row = y * width
            total += pixels[row : row + width].count(index)
        return total

    red_top = count_in_band(COLOR_INDEX["red"], 50, 100)
    yellow_top = count_in_band(COLOR_INDEX["yellow"], 50, 100)
    yellow_accent = count_in_band(COLOR_INDEX["yellow"], 102, 122)
    red_accent = count_in_band(COLOR_INDEX["red"], 102, 122)
    if red_top == 0:
        raise AssertionError(f"顶部没有红色小爱心：{label}")
    if yellow_top != 0 or red_accent != 0:
        raise AssertionError(
            f"颜色映射出现串色：heart_yellow={yellow_top}, accent_red={red_accent} ({label})"
        )
    if yellow_accent == 0:
        raise AssertionError(f"没有黄色小短线：{label}")


def _check_font_fallbacks() -> None:
    """验证 Serif→Sans 回退、LOVE_FONT 缺失与全部字体缺失时的清晰错误。"""
    saved_candidates = render_module.BODY_FONT_CANDIDATES
    saved_cache = dict(render_module._resolved_font_path_cache)
    saved_env = os.environ.pop("LOVE_FONT", None)
    try:
        # 1) Serif 缺失时回退到 Sans
        render_module.BODY_FONT_CANDIDATES = (
            "/no/such/NotoSerifCJK-Medium.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        )
        render_module._resolved_font_path_cache.clear()
        fallback = render_module._resolve_font_path("body")
        if "NotoSansCJK" not in fallback.name:
            raise AssertionError(f"Serif 缺失时未回退到 Sans：{fallback}")

        # 2) 全部缺失时给出包含路径与 LOVE_FONT 的清晰错误
        render_module.BODY_FONT_CANDIDATES = ("/no/such/a.ttc", "/no/such/b.ttc")
        render_module._resolved_font_path_cache.clear()
        try:
            render_module._resolve_font_path("body")
        except FontError as exc:
            message = str(exc)
            if "LOVE_FONT" not in message or "找不到中文字体" not in message:
                raise AssertionError(f"字体缺失错误不够清晰：{message}")
        else:
            raise AssertionError("字体全部缺失时没有报错")

        # 3) LOVE_FONT 指向不存在路径时的清晰错误
        os.environ["LOVE_FONT"] = "/no/such/custom-font.ttc"
        render_module._resolved_font_path_cache.clear()
        try:
            render_module._resolve_font_path("body")
        except FontError as exc:
            message = str(exc)
            if "LOVE_FONT" not in message or "/no/such/custom-font.ttc" not in message:
                raise AssertionError(f"LOVE_FONT 缺失错误不够清晰：{message}")
        else:
            raise AssertionError("LOVE_FONT 指向不存在路径时没有报错")
    finally:
        render_module.BODY_FONT_CANDIDATES = saved_candidates
        render_module._resolved_font_path_cache.clear()
        render_module._resolved_font_path_cache.update(saved_cache)
        os.environ.pop("LOVE_FONT", None)
        if saved_env is not None:
            os.environ["LOVE_FONT"] = saved_env


def _write_shell_previews(shell_base: Path, previews: dict[str, Image.Image]) -> list[str]:
    notes: list[str] = []
    if not shell_base.is_file():
        notes.append(f"外壳底图未找到（{shell_base}），跳过外壳效果图")
        return notes
    base_image = Image.open(shell_base).convert("RGB")
    composed: dict[str, Image.Image] = {}
    for filename, preview in previews.items():
        composed[filename] = compose_shell(base_image, preview)

    baobei = composed["sample_baobei.png"]
    hero = baobei.crop(HERO_CROP)
    hero.save(str(HERO_SHELL_PATH), format="PNG", optimize=True)
    if hero.size != (HERO_CROP[2] - HERO_CROP[0], HERO_CROP[3] - HERO_CROP[1]):
        raise AssertionError(f"hero 尺寸不对：{hero.size}")
    notes.append(f"hero_shell.png -> {HERO_SHELL_PATH} ({hero.size[0]}×{hero.size[1]})")

    WITH_SHELL_DIR.mkdir(parents=True, exist_ok=True)
    for filename, full in composed.items():
        shell = full.crop(WITH_SHELL_CROP)
        stem = Path(filename).stem
        out_path = WITH_SHELL_DIR / f"{stem}_shell.png"
        shell.save(str(out_path), format="PNG", optimize=True)
        expected_size = (WITH_SHELL_CROP[2] - WITH_SHELL_CROP[0], WITH_SHELL_CROP[3] - WITH_SHELL_CROP[1])
        if shell.size != expected_size:
            raise AssertionError(f"外壳图尺寸不对：{out_path} {shell.size}")
        notes.append(f"{out_path.relative_to(PREVIEW_DIR)} ({shell.size[0]}×{shell.size[1]})")
    return notes


def check_render(write_samples: bool, shell_base: Path | None) -> list[str]:
    notes: list[str] = []
    fonts = font_info()
    if not os.environ.get("LOVE_FONT") and "NotoSerifCJK" in fonts["body"]:
        notes.append(f"正文字体：{Path(fonts['body']).name}")
    else:
        notes.append(f"正文字体：{fonts['body']}")
    _check_font_fallbacks()

    previews: dict[str, Image.Image] = {}
    for sample in SAMPLE_MESSAGES:
        text = sample["text"]
        label = sample["from_label"]
        layout = layout_body(text)
        if layout["lines"] != sample["lines"]:
            raise AssertionError(
                f"样例断行不符合预期：{text!r} -> {layout['lines']}，期望 {sample['lines']}"
            )
        frame, image = render_message(text, label)
        if len(frame) != FRAME_BYTES:
            raise AssertionError(f"帧长度不是 {FRAME_BYTES}: {len(frame)}")
        _validate_smooth_preview(image, text)
        _validate_quantized_colors(image, text)
        stats = validate_frame(frame)
        if stats["bytes"] != 172800:
            raise AssertionError("validate_frame 字节数不对")
        for color_name in ("black", "red", "yellow"):
            if stats["index_counts"][COLOR_INDEX[color_name]] == 0:
                raise AssertionError(f"样例缺少 {color_name} 像素：{text}")
        if stats["index_counts"][COLOR_INDEX["blue"]] != 0:
            # 蓝/绿为克制备用色，默认版式不应出现
            raise AssertionError(f"默认版式出现了未预期的蓝色：{text}")

        previews[sample["file"]] = image
        if write_samples:
            save_preview(image, PREVIEW_DIR / sample["file"])
            if sample.get("is_default"):
                DEFAULT_BIN_PATH.parent.mkdir(parents=True, exist_ok=True)
                DEFAULT_BIN_PATH.write_bytes(frame)
        notes.append(
            f"{sample['file']}: {layout['size']}px / {len(layout['lines'])} 行 / "
            f"颜色计数 {stats['index_counts']}"
        )

    # 标点断行与均衡排版检查
    expected_breaks = {
        "不要太努力了，工资都还没有发呢": ["不要太努力了，", "工资都还没有发呢"],
        "今天也要开心，不用当最厉害的人。": ["今天也要开心，", "不用当最厉害的人。"],
        "改变永远都不晚": ["改变永远都不晚"],
        "早安，午安，晚安，好梦。": ["早安，午安，", "晚安，好梦。"],
    }
    for text, expected in expected_breaks.items():
        got = layout_body(text)["lines"]
        if got != expected:
            raise AssertionError(f"断行不符合预期：{text!r} -> {got}，期望 {expected}")

    # 无标点长句：均衡、不出现行首标点和孤字行、不拆常用短语
    long_text = "今天天气真好呀我们一起去公园好好吃饭散步聊天晒太阳看云朵"
    long_layout = layout_body(long_text)
    if len(long_layout["lines"]) > 4:
        raise AssertionError(f"长句行数过多：{long_layout['lines']}")
    if "".join(long_layout["lines"]) != long_text:
        raise AssertionError("长句排版后文字丢失或被改写")
    for line in long_layout["lines"]:
        if len(line) <= 1:
            raise AssertionError(f"出现孤字行：{long_layout['lines']}")
        if line[0] in CLOSING_PUNCT:
            raise AssertionError(f"出现行首标点：{long_layout['lines']}")
    if not any("好好吃饭" in line for line in long_layout["lines"]):
        raise AssertionError(f"常用短语被拆开了：{long_layout['lines']}")
    long_widths = [long_layout["size"] * len(line) for line in long_layout["lines"]]
    if max(long_widths) - min(long_widths) > long_layout["size"] * 2:
        raise AssertionError(f"长句各行宽度不够均衡：{long_layout['lines']}")

    # 边界：1 字、60 字、换行
    for text in ("好", "爱" * MAX_TEXT_CHARS, "第一行\n第二行", "  前后空格  "):
        frame, image = render_message(text, "宝贝")
        validate_frame(frame)
        _validate_smooth_preview(image, text)
        layout = layout_body(text)
        if len(layout["lines"]) > BODY_MAX_LINES:
            raise AssertionError(f"排版行数超过上限：{text!r}")
    sixty = layout_body("爱" * MAX_TEXT_CHARS)
    line_lengths = [len(line) for line in sixty["lines"]]
    if max(line_lengths) - min(line_lengths) > 1:
        raise AssertionError(f"60 字排版不够均衡：{line_lengths}")
    if len(sixty["lines"]) != 6:
        raise AssertionError(f"60 字排版行数不符合预期：{sixty}")

    # 1–60 字边界与非法输入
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

    if write_samples:
        if not DEFAULT_BIN_PATH.is_file() or DEFAULT_BIN_PATH.stat().st_size != FRAME_BYTES:
            raise AssertionError(f"默认底部图未正确写入：{DEFAULT_BIN_PATH}")
        if shell_base is not None:
            notes.extend(_write_shell_previews(shell_base, previews))
        else:
            notes.append("未指定外壳底图，跳过 hero_shell 与 with-shell 生成")
    notes.append(
        f"默认帧 -> {DEFAULT_BIN_PATH} "
        f"({DEFAULT_BIN_PATH.stat().st_size if DEFAULT_BIN_PATH.is_file() else '未生成'})"
    )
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


def _resolve_shell_base(arg_value: str | None) -> Path | None:
    if arg_value:
        return Path(arg_value).expanduser()
    env_value = os.environ.get("LOVE_SHELL_BASE")
    if env_value:
        return Path(env_value).expanduser()
    if DEFAULT_SHELL_BASE.is_file():
        return DEFAULT_SHELL_BASE
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="来自爱的信 K8902 服务端自检")
    parser.add_argument(
        "--write-samples",
        action="store_true",
        help="生成 preview/*.png、preview/with-shell/*.png、hero_shell.png 与 default_love.bin",
    )
    parser.add_argument(
        "--shell-base",
        default=None,
        help="官方外壳底图 webp 路径（默认读环境变量 LOVE_SHELL_BASE 或本机临时路径）",
    )
    args = parser.parse_args(argv)
    shell_base = _resolve_shell_base(args.shell_base)
    if args.shell_base and (shell_base is None or not shell_base.is_file()):
        print(f"自检失败：指定的外壳底图不存在：{shell_base}", file=sys.stderr)
        return 1
    try:
        render_notes = check_render(args.write_samples, shell_base)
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
    print(
        f"全部通过：帧大小 {FRAME_BYTES} 字节；缓冲区 {BUFFER_WIDTH}×{BUFFER_HEIGHT}；"
        f"正文最大宽度 {BODY_MAX_WIDTH}px；最多 {BODY_MAX_LINES} 行。"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
