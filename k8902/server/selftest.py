#!/usr/bin/env python3
"""自检脚本：验证水墨版式/渲染输出、外壳效果图与 app.py 的发信→取信→ack 全链路。

用法：
    python3 selftest.py                 # 只自检，不写仓库文件
    python3 selftest.py --write-samples # 生成 preview/*.png、preview/with-shell/*.png、
                                        # preview/hero_shell.png 与 firmware/res/default_love.bin
    python3 selftest.py --write-samples --shell-base /path/to/shell-base.webp
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import hmac
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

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

import render as render_module  # noqa: E402
from app import create_app  # noqa: E402
from oss_inbox import (  # noqa: E402
    OssError,
    inbox_prefix as oss_inbox_prefix,
    load_config as load_oss_config,
    presign_get_url,
    sync_device_inbox,
)
from publish_oss import publish_device  # noqa: E402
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
    FOOTER_BRAND_TEXT,
    FontError,
    LETTER_BASE_FONT_SIZE,
    LETTER_MAX_FONT_SIZE,
    LETTER_MIN_FONT_SIZE,
    LONG_BODY_BOTTOM,
    LONG_BODY_TOP,
    LONG_MAX_LINES,
    MAX_LONG_TEXT_CHARS,
    MAX_TEXT_CHARS,
    MAX_TITLE_CHARS,
    ONE_PAGE_MAX_CHARS,
    PALETTE_RGB,
    RED_INDEX,
    GREEN_INDEX,
    BLUE_INDEX,
    INK_INDEX,
    YELLOW_INDEX,
    WHITE_INDEX,
    RenderError,
    font_info,
    frame_to_pixels,
    image_to_frame,
    layout_body,
    layout_long_pages,
    render_message,
    render_pages,
    render_plate,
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

PAPER = PALETTE_RGB[WHITE_INDEX]


def _is_dark(pixel: tuple[int, int, int], threshold: int = 110) -> bool:
    return max(pixel) < threshold


def _is_red(pixel: tuple[int, int, int]) -> bool:
    r, g, b = pixel
    return r > 140 and g < 120 and b < 110 and r - g > 60


def _is_green(pixel: tuple[int, int, int]) -> bool:
    r, g, b = pixel
    return g > 85 and g > r + 10 and g >= b + 5 and r < 140


def _is_blue(pixel: tuple[int, int, int]) -> bool:
    r, g, b = pixel
    return b > 105 and b > r + 10 and g > 95 and r < 170


def _dark_bbox(image: Image.Image, box: tuple[int, int, int, int]):
    region = image.crop(box)
    width, height = region.size
    pixels = region.load()
    min_x, min_y = width, height
    max_x, max_y = -1, -1
    for y in range(height):
        for x in range(width):
            if _is_dark(pixels[x, y]):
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
    return (min_x + box[0], min_y + box[1], max_x + box[0], max_y + box[1])


def _count_pixels(image: Image.Image, box: tuple[int, int, int, int], predicate) -> int:
    region = image.crop(box)
    width, height = region.size
    pixels = region.load()
    total = 0
    for y in range(height):
        for x in range(width):
            if predicate(pixels[x, y]):
                total += 1
    return total


def _validate_smooth_ink_preview(image: Image.Image, label: str) -> None:
    if image.size != (DESIGN_WIDTH, DESIGN_HEIGHT):
        raise AssertionError(f"预览图尺寸不对：{image.size}")
    if image.mode != "RGB":
        raise AssertionError(f"预览图应为平滑 RGB 图：{image.mode}")
    colors = image.getcolors(maxcolors=1_000_000)
    if colors is None or len(colors) < 500:
        raise AssertionError(f"预览图缺少平滑水墨灰阶层次：{len(colors or [])} 色 ({label})")

    # 纸白四角（宣纸底）
    for xy in ((0, 0), (DESIGN_WIDTH - 1, 0), (0, DESIGN_HEIGHT - 1), (DESIGN_WIDTH - 1, DESIGN_HEIGHT - 1)):
        pixel = image.getpixel(xy)
        if sum(abs(pixel[i] - PAPER[i]) for i in range(3)) > 8:
            raise AssertionError(f"角落不是宣纸底色：{xy} -> {pixel} ({label})")

    # 顶部落款与正文：墨字 + 印章必须在安全区内
    text_bbox = _dark_bbox(image, (0, 0, DESIGN_WIDTH, 552))
    if text_bbox is None:
        raise AssertionError(f"顶部/正文没有墨字：{label}")
    min_x, min_y, max_x, max_y = text_bbox
    if min_x < 42 or max_x > DESIGN_WIDTH - 42 or min_y < 50 or max_y > 545:
        raise AssertionError(f"落款或正文超出安全边距：{text_bbox} ({label})")
    footer_bbox = _dark_bbox(image, (0, 660, DESIGN_WIDTH, 700))
    if footer_bbox is None:
        raise AssertionError(f"页脚没有小字：{label}")
    if footer_bbox[0] < 60 or footer_bbox[2] > DESIGN_WIDTH - 60:
        raise AssertionError(f"页脚位置异常：{footer_bbox} ({label})")
    if not (660 <= footer_bbox[1] and footer_bbox[3] <= 692):
        raise AssertionError(f"页脚纵向位置异常：{footer_bbox} ({label})")

    # 朱红小印：顶部落款印 + 页脚小印
    red_top = _count_pixels(image, (0, 50, DESIGN_WIDTH, 110), _is_red)
    red_footer = _count_pixels(image, (0, 655, DESIGN_WIDTH, 700), _is_red)
    if red_top <= 0 or red_footer <= 0:
        raise AssertionError(f"缺少朱红小印：top={red_top}, footer={red_footer} ({label})")
    if _count_pixels(image, (0, 115, DESIGN_WIDTH, 650), _is_red) != 0:
        raise AssertionError(f"正文/山水区出现了多余红色：{label}")

    # 淡墨远山（平滑灰阶）+ 竹叶墨绿 + 水纹淡青
    mountain_non_paper = _count_pixels(
        image,
        (0, 560, DESIGN_WIDTH, 656),
        lambda p: sum(abs(p[i] - PAPER[i]) for i in range(3)) > 12,
    )
    if mountain_non_paper < 3000:
        raise AssertionError(f"底部淡墨远山/竹叶/水纹太少：{mountain_non_paper} ({label})")
    if _count_pixels(image, (0, 575, 150, 662), _is_green) <= 0:
        raise AssertionError(f"左下角竹叶缺少墨绿：{label}")
    if _count_pixels(image, (110, 635, 420, 660), _is_blue) <= 0:
        raise AssertionError(f"底部缺少淡青水纹：{label}")

    # 右上角水墨圆相（很淡的灰）
    enso_region = image.crop((360, 118, 446, 202))
    enso_diffs = 0
    epix = enso_region.load()
    for y in range(enso_region.height):
        for x in range(enso_region.width):
            if sum(abs(epix[x, y][i] - PAPER[i]) for i in range(3)) > 8:
                enso_diffs += 1
    if enso_diffs < 150:
        raise AssertionError(f"右上角水墨圆相太淡或缺失：{enso_diffs} ({label})")


def _validate_plate_art(plate: Image.Image, frame_stats: dict, label: str) -> None:
    pixels = plate.tobytes()
    width, height = plate.size
    if plate.size != (DESIGN_WIDTH, DESIGN_HEIGHT) or plate.mode != "P":
        raise AssertionError(f"点阵图应为 480×720 P 模式：{plate.size} {plate.mode}")

    counts = {i: pixels.count(i) for i in sorted(render_module.VALID_INDICES)}
    if counts != frame_stats["index_counts"]:
        raise AssertionError(f"点阵图与旋转后的帧颜色计数不一致：{counts} vs {frame_stats}")
    if counts[YELLOW_INDEX] != 0:
        raise AssertionError(f"不应出现黄色：{counts[YELLOW_INDEX]}")
    for must in (INK_INDEX, RED_INDEX, GREEN_INDEX, BLUE_INDEX):
        if counts[must] == 0:
            raise AssertionError(f"缺少颜色索引 {must}：{counts}")
    if counts[WHITE_INDEX] / (width * height) < 0.85:
        raise AssertionError(f"留白不足：{counts}")
    if counts[RED_INDEX] > 0.015 * width * height:
        raise AssertionError(f"朱红过多不够克制：{counts[RED_INDEX]}")
    if counts[GREEN_INDEX] > 0.015 * width * height:
        raise AssertionError(f"墨绿过多不够克制：{counts[GREEN_INDEX]}")
    if counts[BLUE_INDEX] > 0.010 * width * height:
        raise AssertionError(f"淡青过多不够克制：{counts[BLUE_INDEX]}")

    def region_indices(x0: int, y0: int, x1: int, y1: int, index: int) -> int:
        total = 0
        for y in range(y0, y1):
            row = y * width
            for x in range(x0, x1):
                if pixels[row + x] == index:
                    total += 1
        return total

    def outside_region(index: int, regions: list[tuple[int, int, int, int]]) -> int:
        total = 0
        for y in range(height):
            row = y * width
            for x in range(width):
                if pixels[row + x] != index:
                    continue
                if any(x0 <= x < x1 and y0 <= y < y1 for x0, y0, x1, y1 in regions):
                    continue
                total += 1
        return total

    # 朱红只出现在顶部落款印与页脚小印
    if region_indices(0, 50, width, 110, RED_INDEX) <= 0:
        raise AssertionError(f"顶部缺少朱红落款印：{label}")
    if region_indices(0, 655, width, 700, RED_INDEX) <= 0:
        raise AssertionError(f"页脚缺少朱红小印：{label}")
    if outside_region(RED_INDEX, [(0, 50, width, 110), (0, 655, width, 700)]) != 0:
        raise AssertionError(f"朱红印章位置不对：{label}")

    # 墨绿只在左下竹叶区域，淡青只在底部水纹带
    if region_indices(0, 570, 150, 665, GREEN_INDEX) <= 0:
        raise AssertionError(f"左下角竹叶缺少墨绿：{label}")
    if outside_region(GREEN_INDEX, [(0, 570, 150, 665)]) != 0:
        raise AssertionError(f"墨绿出现在竹叶之外：{label}")
    if region_indices(100, 630, 430, 662, BLUE_INDEX) <= 0:
        raise AssertionError(f"底部缺少淡青水纹：{label}")
    if outside_region(BLUE_INDEX, [(100, 630, 430, 662)]) != 0:
        raise AssertionError(f"淡青出现在水纹之外：{label}")

    # 远山用点阵疏密表现淡墨：既要有墨点，也不能糊成实心黑块
    mountain_total = 480 * (656 - 560)
    mountain_black = region_indices(0, 560, width, 656, INK_INDEX)
    ratio = mountain_black / mountain_total
    if mountain_black < 800 or not (0.03 <= ratio <= 0.35):
        raise AssertionError(
            f"远山点阵密度异常：black={mountain_black}, ratio={ratio:.3f} ({label})"
        )

    # 正文墨字要清晰
    if region_indices(0, 140, width, 548, INK_INDEX) < 800:
        raise AssertionError(f"正文墨字像素过少：{label}")


def _check_font_fallbacks() -> None:
    """验证楷体/宋体→Sans 回退、LOVE_FONT 缺失与全部字体缺失时的清晰错误。"""
    saved_candidates = render_module.BODY_FONT_CANDIDATES
    saved_cache = dict(render_module._resolved_font_path_cache)
    saved_env = os.environ.pop("LOVE_FONT", None)
    try:
        render_module.BODY_FONT_CANDIDATES = (
            "/no/such/ukai.ttc",
            "/no/such/NotoSerifCJK-Medium.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        )
        render_module._resolved_font_path_cache.clear()
        fallback = render_module._resolve_font_path("body")
        if "NotoSansCJK" not in fallback.name:
            raise AssertionError(f"楷体/宋体缺失时未回退到 Sans：{fallback}")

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


def compose_shell(base_image: Image.Image, preview_image: Image.Image) -> Image.Image:
    if base_image.size != SHELL_SIZE:
        raise AssertionError(f"外壳底图尺寸应为 {SHELL_SIZE}，实际为 {base_image.size}")
    left, top, right, bottom = SCREEN_BOX
    screen_w, screen_h = right - left, bottom - top
    sample = preview_image.convert("RGB")
    if sample.size != (DESIGN_WIDTH, DESIGN_HEIGHT):
        raise AssertionError(f"样张尺寸不对：{sample.size}")
    background = sample.getpixel((0, 0))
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
        expected_size = (
            WITH_SHELL_CROP[2] - WITH_SHELL_CROP[0],
            WITH_SHELL_CROP[3] - WITH_SHELL_CROP[1],
        )
        if shell.size != expected_size:
            raise AssertionError(f"外壳图尺寸不对：{out_path} {shell.size}")
        notes.append(f"{out_path.relative_to(PREVIEW_DIR)} ({shell.size[0]}×{shell.size[1]})")
    return notes


def check_render(write_samples: bool, shell_base: Path | None) -> list[str]:
    notes: list[str] = []
    if FOOTER_BRAND_TEXT != "墨书 · InkBook":
        raise AssertionError(f"页脚品牌文案不符合预期：{FOOTER_BRAND_TEXT!r}")
    footer_font = render_module.get_font(render_module.LONG_FOOTER_TEXT_SIZE, "footer")
    long_footer_width = footer_font.getlength(FOOTER_BRAND_TEXT) / render_module.SUPERSAMPLE
    if render_module.LONG_FOOTER_MARGIN_X + long_footer_width + 6 + 14 >= 340:
        raise AssertionError(
            f"长信页脚品牌文案过宽，可能与页码重叠：{long_footer_width:.1f}px"
        )
    fonts = font_info()
    body_name = Path(fonts["body"]).name
    if not os.environ.get("LOVE_FONT") and ("ukai" in body_name.lower() or "NotoSerifCJK" in body_name):
        notes.append(f"正文字体：{body_name}")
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
        stats = validate_frame(frame)
        if stats["bytes"] != 172800:
            raise AssertionError("validate_frame 字节数不对")
        plate = render_plate(text, label)
        _validate_smooth_ink_preview(image, text)
        _validate_plate_art(plate, stats, text)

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

    for text in ("好", "爱" * MAX_TEXT_CHARS, "第一行\n第二行", "  前后空格  "):
        frame, image = render_message(text, "宝贝")
        validate_frame(frame)
        plate = render_plate(text, "宝贝")
        _validate_plate_art(plate, validate_frame(frame), text)
        if image.mode != "RGB":
            raise AssertionError("预览图应为平滑 RGB 图")
        if len(layout_body(text)["lines"]) > BODY_MAX_LINES:
            raise AssertionError(f"排版行数超过上限：{text!r}")
    sixty = layout_body("爱" * MAX_TEXT_CHARS)
    line_lengths = [len(line) for line in sixty["lines"]]
    if max(line_lengths) - min(line_lengths) > 1:
        raise AssertionError(f"60 字排版不够均衡：{line_lengths}")
    if len(sixty["lines"]) != 6:
        raise AssertionError(f"60 字排版行数不符合预期：{sixty}")

    for bad in ("", "   \n\t ", "爱" * (MAX_TEXT_CHARS + 1)):
        try:
            render_message(bad, "宝贝")
        except RenderError:
            pass
        else:
            raise AssertionError(f"非法正文未被拒绝：{bad!r}")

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

    try:
        image_to_frame(image, rotation=45)
    except RenderError:
        pass
    else:
        raise AssertionError("非法旋转角度未被拦截")

    # 长信自动分页渲染：多页、每页 172800 字节、合法 6 色、标题/页脚页码/正文不越界
    long_title = "给宝贝的信 · 周末小记"
    long_sample_text = (
        "宝贝，周末快乐！今天想和你聊聊最近发生的一些小事。\n\n"
        "早上起来的时候，窗外阳光很好，风轻轻吹着树叶，路上已经有不少人在散步了。"
        "我泡了一杯热茶，坐在桌边慢慢把今天想说的话写下来。\n\n"
        "最近我开始学着把生活里的小事记下来：读到了哪一本有趣的书，"
        "听到了哪一首喜欢的歌，遇到了哪些值得记住的人。"
        "这些事情看起来很小，可回头再看的时候，会发现它们拼成了我们的日子。\n\n"
        "如果周末天气不错，我们也可以一起去公园走走，看看树上的叶子，"
        "听听小鸟的声音，再找个安静的地方坐一会儿。"
        "遇到有趣的事情，记得把它写下来，等下次见面的时候讲给我听。\n\n"
        "学习并不只是为了考试，而是为了让你以后有更多选择，"
        "可以去看更大的世界，去认识有趣的朋友，去尝试没有做过的事情。"
        "遇到困难的时候不要着急，慢慢想办法，也可以随时告诉家人。\n\n"
        "认真吃饭，好好睡觉，保持好奇，也记得对自己温柔一点。"
        "无论什么时候，我都愿意听你分享，也愿意陪你一点点长大。\n\n"
        "有时候计划好的事情没有按想象发生，也没关系。"
        "把注意力放回眼前，做好今天能做的一件小事，就已经很好了。\n\n"
        "希望这一周的你，平安、开心、有新的发现。\n\n永远爱你的家人"
    )
    long_layouts = layout_long_pages(long_sample_text, "爸爸", long_title)
    long_images = render_pages(long_sample_text, "爸爸", long_title, previews=True)
    if len(long_images) != len(long_layouts) or len(long_images) < 3:
        raise AssertionError(f"长信分页数量异常：{len(long_images)} / {len(long_layouts)}")
    if "".join("".join(page.lines) for page in long_images).replace(" ", "") != (
        "".join(long_sample_text.split())
    ):
        raise AssertionError("长信分页后文字丢失或被改写")
    for index, page in enumerate(long_images, 1):
        if page.page_no != index or page.page_count != len(long_images):
            raise AssertionError(f"长信页码异常：{page.page_no}/{page.page_count}")
        if len(page.frame) != FRAME_BYTES:
            raise AssertionError(f"长信第 {index} 页帧长度不是 {FRAME_BYTES}")
        if not (1 <= page.char_count <= 160):
            raise AssertionError(f"长信第 {index} 页字数超出目标：{page.char_count}")
        if len(page.lines) > LONG_MAX_LINES:
            raise AssertionError(f"长信第 {index} 页行数过多：{len(page.lines)}")
        if page.font_size != LETTER_BASE_FONT_SIZE:
            raise AssertionError(
                f"长信分页应使用基础大字号 {LETTER_BASE_FONT_SIZE}px：{page.font_size}"
            )
        if index < len(long_images) and page.char_count < 80:
            raise AssertionError(f"长信非末页字数过少：{page.char_count}")
        stats = validate_frame(page.frame)
        counts = stats["index_counts"]
        if counts[YELLOW_INDEX] != 0:
            raise AssertionError(f"长信第 {index} 页出现了黄色：{counts}")
        for must in (INK_INDEX, RED_INDEX, GREEN_INDEX, BLUE_INDEX):
            if counts[must] == 0:
                raise AssertionError(f"长信第 {index} 页缺少颜色索引 {must}：{counts}")
        if page.image is None or page.image.size != (DESIGN_WIDTH, DESIGN_HEIGHT):
            raise AssertionError(f"长信第 {index} 页预览图尺寸不对")
        if page.image.mode != "RGB":
            raise AssertionError("长信预览图应为平滑 RGB 图")
        body_bbox = _dark_bbox(
            page.image, (0, LONG_BODY_TOP, DESIGN_WIDTH, LONG_BODY_BOTTOM + 4)
        )
        if body_bbox is None or body_bbox[3] > LONG_BODY_BOTTOM:
            raise AssertionError(f"长信正文越界：{body_bbox} (page {index})")
        page_bbox = _dark_bbox(page.image, (340, 655, DESIGN_WIDTH, 710))
        if (
            page_bbox is None
            or page_bbox[2] - page_bbox[0] < 18
            or page_bbox[1] <= LONG_BODY_BOTTOM
        ):
            raise AssertionError(f"长信页脚页码不可见：{page_bbox} (page {index})")
    first_title_bbox = _dark_bbox(
        long_images[0].image, (0, 30, DESIGN_WIDTH, LONG_BODY_TOP)
    )
    if first_title_bbox is None or first_title_bbox[2] - first_title_bbox[0] < 60:
        raise AssertionError(f"长信第一页顶部没有标题：{first_title_bbox}")
    first_body_bbox = _dark_bbox(
        long_images[0].image, (0, LONG_BODY_TOP, DESIGN_WIDTH, LONG_BODY_BOTTOM + 4)
    )
    if first_body_bbox is None or first_title_bbox[3] >= first_body_bbox[1]:
        raise AssertionError(
            f"长信标题与正文重叠：title={first_title_bbox}, body={first_body_bbox}"
        )

    # 一页内能放下的短文自动放大字号；接近一页容量使用 30–34px 基础大字。
    adaptive_short = render_pages("记得喝水，今天也要好好吃饭。", "宝贝", previews=True)
    if len(adaptive_short) != 1 or adaptive_short[0].page_count != 1:
        raise AssertionError("短文渲染器应返回单页")
    if not (40 <= adaptive_short[0].font_size <= LETTER_MAX_FONT_SIZE):
        raise AssertionError(f"短文未自动放大字号：{adaptive_short[0].font_size}")
    validate_frame(adaptive_short[0].frame)
    adaptive_sixty = render_pages("爱" * 60, "宝贝")
    if len(adaptive_sixty) != 1 or adaptive_sixty[0].font_size < 40:
        raise AssertionError(
            f"60 字来信未自动放大字号：{adaptive_sixty[0].font_size}"
        )
    base_sentence = "今天也要好好吃饭，记得早点睡觉，周末一起去公园散步。"
    weather = "天气好的时候，可以看看窗外的树和天上的云。"
    max_one_page_text = (base_sentence + weather * 10)[:ONE_PAGE_MAX_CHARS]
    if len(max_one_page_text) != ONE_PAGE_MAX_CHARS:
        raise AssertionError("一页上限样例长度不对")
    max_one_page = render_pages(max_one_page_text, "爸爸", "一页信笺", previews=True)
    if len(max_one_page) != 1 or max_one_page[0].page_count != 1:
        raise AssertionError("一页上限内的来信应排成单页")
    if not (
        LETTER_MIN_FONT_SIZE
        <= max_one_page[0].font_size
        <= LETTER_BASE_FONT_SIZE + 2
    ):
        raise AssertionError(
            f"接近一页容量的字号超出基础范围：{max_one_page[0].font_size}"
        )
    validate_frame(max_one_page[0].frame)
    single_long_page = render_pages(
        "简短但超过六十字的一封信，用来确认来信渲染器也能只排出一页。", "宝贝"
    )
    if len(single_long_page) != 1 or single_long_page[0].page_count != 1:
        raise AssertionError("来信渲染器对短文本应返回单页")
    if single_long_page[0].font_size < 40:
        raise AssertionError("短文单页应使用大字号")
    validate_frame(single_long_page[0].frame)

    for bad_long in ("", "   \n\t ", "爱" * (MAX_LONG_TEXT_CHARS + 1)):
        try:
            render_pages(bad_long, "爸爸")
        except RenderError:
            pass
        else:
            raise AssertionError(f"非法长信正文未被拒绝：{bad_long[:20]!r}")
    try:
        render_pages("正文", "爸爸", "标" * (MAX_TITLE_CHARS + 1))
    except RenderError:
        pass
    else:
        raise AssertionError("超长标题未被拒绝")
    notes.append(
        f"大字来信：短文 14 字 {adaptive_short[0].font_size}px 单页；"
        f"{ONE_PAGE_MAX_CHARS} 字 {max_one_page[0].font_size}px 单页；"
        f"长信 {len(long_sample_text)} 字 -> {len(long_images)} 页"
        f"（{LETTER_BASE_FONT_SIZE}px，每页 "
        f"{min(p.char_count for p in long_images)}–{max(p.char_count for p in long_images)} 字 / "
        f"{min(len(p.lines) for p in long_images)}–{max(len(p.lines) for p in long_images)} 行）"
    )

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

        resp = client.get("/")
        assert resp.status_code == 200
        landing = resp.get_data(as_text=True)
        assert "墨书 · K8902 本地服务" in landing, "本地服务首页缺少新品牌"
        resp = client.get(f"/send/{invite}")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "写一封墨书来信" in html and "来自 · 宝贝" in html, "投信页缺少标题或默认来源"
        assert "<footer>墨书 · InkBook</footer>" in html, "投信页页脚缺少新品牌"
        assert 'maxlength="150"' in html and "一页最多" in html, "投信页缺少一页字数上限提示"
        assert client.get("/send/not-a-real-invite").status_code == 404
        resp = client.get("/api/v1/capabilities")
        assert resp.status_code == 200
        capabilities = resp.get_json()
        assert capabilities["one_page_max_chars"] == ONE_PAGE_MAX_CHARS
        assert capabilities["letter_max_chars"] == ONE_PAGE_MAX_CHARS
        assert capabilities["letter_base_font_size"] == LETTER_BASE_FONT_SIZE
        assert capabilities["letter_min_font_size"] == LETTER_MIN_FONT_SIZE
        assert capabilities["letter_max_font_size"] == LETTER_MAX_FONT_SIZE
        assert capabilities["frame_bytes"] == FRAME_BYTES
        assert resp.headers.get("Cache-Control") == "no-store"
        notes.append(
            f"投信页 GET 200 / 无效链接 404；capabilities 返回 one_page_max_chars={ONE_PAGE_MAX_CHARS}"
        )

        resp = client.get(f"/api/v1/devices/{device_id}/next", headers=auth)
        assert resp.status_code == 204, resp.status_code
        assert resp.headers.get("Cache-Control") == "no-store"

        assert client.get(f"/api/v1/devices/{device_id}/next").status_code == 401
        assert (
            client.get(
                f"/api/v1/devices/{device_id}/next",
                headers={"Authorization": "Bearer wrong-token"},
            ).status_code
            == 401
        )

        bad_cases = [
            ({}, 400),
            ({"text": "   "}, 400),
            ({"text": "爱" * (MAX_LONG_TEXT_CHARS + 1)}, 400),
            ({"text": "爱" * (ONE_PAGE_MAX_CHARS + 1)}, 400),
            ({"text": "加我微信聊"}, 400),
            ({"text": "看看 https://example.com"}, 400),
            ({"text": "记得喝水", "from_label": "很" * 13}, 400),
            ({"text": "记得喝水", "title": "标" * (MAX_TITLE_CHARS + 1)}, 400),
            ({"text": "记得喝水", "kind": "unknown"}, 400),
        ]
        for payload, status in bad_cases:
            resp = client.post(f"/api/v1/invites/{invite}/messages", json=payload)
            assert resp.status_code == status, (payload, resp.status_code, resp.get_json())
            assert resp.get_json().get("error"), "错误响应应包含中文提示"
        resp = client.post(
            f"/api/v1/invites/{invite}/messages",
            json={"text": "爱" * (ONE_PAGE_MAX_CHARS + 1)},
        )
        assert resp.status_code == 400
        over_error = resp.get_json().get("error", "")
        assert (
            f"一页最多约 {ONE_PAGE_MAX_CHARS} 字" in over_error
            and f"请精简到 {ONE_PAGE_MAX_CHARS} 字以内再寄出" in over_error
        ), over_error
        assert (
            client.post("/api/v1/invites/nope/messages", json={"text": "你好"}).status_code
            == 404
        )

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

        text2 = "今天也要开心"
        resp = client.post(
            f"/api/v1/invites/{invite}/messages",
            data={"text": text2, "from_label": "自己"},
        )
        assert resp.status_code == 201, resp.get_json()
        msg2 = resp.get_json()
        assert msg2["text"] == text2 and msg2["from_label"] == "自己"
        notes.append("发信校验 + JSON/表单投递成功")

        resp = client.get(f"/api/v1/devices/{device_id}/next", headers=auth)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        body = resp.get_json()
        assert body["message_id"] == msg1["message_id"]
        assert body["image_url"] == f"/api/v1/images/{msg1['message_id']}.bin"
        assert body["image_bytes"] == FRAME_BYTES

        resp = client.get(f"/api/v1/devices/{device_id}/next", headers=auth)
        assert resp.status_code == 200 and resp.get_json()["message_id"] == msg1["message_id"]

        image_url = body["image_url"]
        assert client.get(image_url).status_code == 401
        assert client.get(image_url, headers={"Authorization": "Bearer wrong"}).status_code == 401
        resp = client.get(image_url, headers=auth)
        assert resp.status_code == 200
        frame1 = resp.get_data()
        assert len(frame1) == FRAME_BYTES
        validate_frame(frame1)
        assert resp.headers.get("Cache-Control") == "no-store"

        assert client.get("/api/v1/images/msg_missing.bin", headers=auth).status_code == 404

        ack_url = f"/api/v1/devices/{device_id}/messages/{msg1['message_id']}/ack"
        assert client.post(ack_url).status_code == 401
        resp = client.post(ack_url, headers=auth, json={"shown_seconds": 30})
        assert resp.status_code == 200, resp.get_json()
        assert resp.get_json()["status"] == "acked"
        resp = client.post(ack_url, headers=auth, json={})
        assert resp.status_code == 200 and resp.get_json().get("already_acked") is True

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


def _seed_subprocess_env() -> dict:
    env = os.environ.copy()
    try:
        import flask  # type: ignore

        flask_parent = str(Path(flask.__file__).resolve().parent.parent)
        existing = env.get("PYTHONPATH", "")
        parts = [p for p in existing.split(os.pathsep) if p] if existing else []
        if flask_parent not in parts:
            parts.insert(0, flask_parent)
        env["PYTHONPATH"] = os.pathsep.join(parts)
    except Exception:
        pass
    return env


def check_long_and_loop() -> list[str]:
    notes: list[str] = []
    with tempfile.TemporaryDirectory(prefix="love-long-") as tmp:
        app = create_app(tmp)
        seed = app.config.get("SEED_INFO")
        if not seed:
            raise AssertionError("空数据库没有自动生成示例设备与邀请码")
        device_id = seed["device_id"]
        token = seed["device_token"]
        invite = seed["invite_token"]
        auth = {"Authorization": f"Bearer {token}"}
        client = app.test_client()

        db_path = Path(tmp) / "love.sqlite3"
        one_page_title = "一页信笺 · 大字号"
        base_sentence = "今天也要好好吃饭，记得早点睡觉，周末一起去公园散步。"
        weather = "天气好的时候，可以看看窗外的树和天上的云。"
        one_page_text = (base_sentence + weather * 10)[:ONE_PAGE_MAX_CHARS]
        resp = client.post(
            f"/api/v1/invites/{invite}/messages",
            json={
                "text": one_page_text,
                "from_label": "爸爸",
                "title": one_page_title,
                "kind": "note",
            },
        )
        assert resp.status_code == 201, resp.get_json()
        one_page_resp = resp.get_json()
        if one_page_resp["page_count"] != 1 or len(one_page_resp["message_ids"]) != 1:
            raise AssertionError(f"一页上限内的来信应只占一页：{one_page_resp}")
        assert one_page_resp["title"] == one_page_title
        assert one_page_resp["image_bytes"] == FRAME_BYTES
        resp = client.get(f"/api/v1/devices/{device_id}/next", headers=auth)
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["message_id"] == one_page_resp["message_id"]
        assert body["page_count"] == 1 and body["kind"] == "note"
        image_resp = client.get(body["image_url"], headers=auth)
        assert image_resp.status_code == 200
        validate_frame(image_resp.get_data())
        ack = client.post(
            f"/api/v1/devices/{device_id}/messages/{one_page_resp['message_id']}/ack",
            headers=auth,
            json={"shown_seconds": 30},
        )
        assert ack.status_code == 200
        resp = client.get(f"/api/v1/devices/{device_id}/next", headers=auth)
        assert resp.status_code == 204
        notes.append(
            f"一页来信 POST（{ONE_PAGE_MAX_CHARS} 字）-> 单页 -> next/下载/ack -> 204 通过"
        )

        # 循环队列：用 seed_letters.py 导入 2 封测试信，验证 loop=1 读完回到第一页与幂等重跑
        seed_device = "860000000000777"
        seed_token = "dev_seed_fixed_token_123"
        seed_auth = {"Authorization": f"Bearer {seed_token}"}
        letters_json = Path(tmp) / "test_letters.json"
        letters_data = [
            {
                "order": 1,
                "title": "给宝贝的信 · 第一封测试信",
                "from_label": "爸爸",
                "text": (
                    "宝贝，你好！这是第一封测试信。\n\n"
                    "爸爸想告诉你，无论你在哪里，爸爸都会陪着你。"
                    "记得好好吃饭，记得早点睡觉，记得抬头看看天上的云。"
                    "生活里会有很多有趣的小事，也会有让你难过的时候，"
                    "这些都可以慢慢讲给爸爸听。\n\n"
                    "今天爸爸想和你聊聊写信这件事。文字是很奇妙的，"
                    "它能把心里的话留下来，也能让想念的人读到。"
                    "你可以写下今天吃到的好吃的，也可以写下你在学校遇到的朋友，"
                    "还可以画一朵小花送给爸爸。\n\n"
                    "写信的时候不用着急，想到什么就写什么，哪怕只有一句话也很好。"
                    "爸爸收到以后会认真读，也会把你写的话好好收起来。"
                    "等下次见面，我们可以一起读一读，再聊聊你最近新学会的字。"
                    "周末的时候，爸爸也会去公园走走，看看树上的叶子和天上的云。"
                    "每次看到好看的风景，都会想如果你也在身边就好了。"
                    "\n\n" + "爱你的爸爸"
                ),
            },
            {
                "order": 2,
                "title": "给宝贝的信 · 第二封测试信",
                "from_label": "爸爸",
                "text": (
                    "宝贝，周末快乐！这是第二封测试信。\n\n"
                    "我们聊聊这个周末做了什么好玩的事情，"
                    "聊聊你喜欢的书、喜欢的画，还有下一次想去的地方。"
                    "等下次见面的时候，爸爸想和你一起去公园散步，"
                    "一起看看树叶和天空，再一起吃一顿热乎乎的饭。\n\n"
                    "周末其实很特别，它藏在等待和期待里面。"
                    "从周三开始，我们就可以慢慢想想周末要做什么，"
                    "可以给朋友打个电话，也可以安安静静地把心情写下来。"
                    "爸爸觉得，认真度过周末的人，也会认真度过每一天。\n\n"
                    "你最近有没有读到喜欢的漫画或者故事书呢？"
                    "如果有，下次写信的时候也可以告诉爸爸，爸爸很想听你分享。"
                    "我们还可以一起想想下一次放假要去哪里玩，一起做些什么有趣的事情。"
                    "无论什么时候，只要你愿意说，爸爸都会认真听。"
                    "希望这一周你也能开开心心的，每天都有新的发现。"
                    "\n\n" + "永远爱你的爸爸"
                ),
            },
        ]
        letters_json.write_text(
            json.dumps(letters_data, ensure_ascii=False), encoding="utf-8"
        )
        seed_script = SERVER_DIR / "seed_letters.py"
        seed_cmd = [
            sys.executable,
            str(seed_script),
            "--json",
            str(letters_json),
            "--device",
            seed_device,
            "--name",
            "测试工牌",
            "--label",
            "爸爸",
            "--token",
            seed_token,
            "--data-dir",
            tmp,
        ]
        env = _seed_subprocess_env()
        first_run = subprocess.run(
            seed_cmd, capture_output=True, text=True, env=env, timeout=120
        )
        if first_run.returncode != 0:
            raise AssertionError(
                f"seed_letters.py 首次运行失败：{first_run.stderr}\n{first_run.stdout}"
            )
        if seed_token not in first_run.stdout or "/send/" not in first_run.stdout:
            raise AssertionError(f"seed_letters.py 未打印 token/投信链接：{first_run.stdout}")

        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        seed_rows = conn.execute(
            "SELECT id, kind, title, page_no, page_count, loop, status, "
            "shown_at, acked_at FROM messages WHERE device_id = ? "
            "ORDER BY created_at, rowid",
            (seed_device,),
        ).fetchall()
        conn.close()
        total_seed_pages = len(seed_rows)
        if total_seed_pages < 4:
            raise AssertionError(f"seed_letters.py 导入页数异常：{total_seed_pages}")
        seed_ids = [row["id"] for row in seed_rows]
        for row in seed_rows:
            assert row["kind"] == "daughter" and row["loop"] == 1
            assert row["status"] == "pending" and row["page_no"] >= 1
            if row["title"] not in {item["title"] for item in letters_data}:
                raise AssertionError(f"seed 信标题异常：{row['title']}")
        first_letter_pages = sum(
            1 for row in seed_rows if row["title"] == letters_data[0]["title"]
        )
        expected_titles = [letters_data[0]["title"]] * first_letter_pages + [
            letters_data[1]["title"]
        ] * (len(seed_rows) - first_letter_pages)
        if first_letter_pages < 2 or [row["title"] for row in seed_rows] != expected_titles:
            raise AssertionError("seed 信件入队顺序不是按 order 排列")

        first_page_id = seed_ids[0]

        def fetch_and_ack(
            expected_id: str,
            *,
            expect_kind: str | None = None,
            expect_loop: bool | None = None,
            expect_title: str | None = None,
            expect_page_no: int | None = None,
            expect_page_count: int | None = None,
        ) -> dict:
            resp = client.get(f"/api/v1/devices/{seed_device}/next", headers=seed_auth)
            assert resp.status_code == 200, resp.get_data(as_text=True)
            body = resp.get_json()
            if body["message_id"] != expected_id:
                raise AssertionError(
                    "取信顺序异常：期望 "
                    f"{expected_id}，实际 {body['message_id']}"
                    f"（{body.get('title')} p{body.get('page_no')}/{body.get('page_count')}）"
                )
            if expect_kind is not None and body.get("kind") != expect_kind:
                raise AssertionError(f"kind 异常：{body}")
            if expect_loop is not None and body.get("loop") is not expect_loop:
                raise AssertionError(f"loop 异常：{body}")
            if expect_title is not None and body.get("title") != expect_title:
                raise AssertionError(f"title 异常：{body}")
            if expect_page_no is not None and body.get("page_no") != expect_page_no:
                raise AssertionError(f"page_no 异常：{body}")
            if expect_page_count is not None and body.get("page_count") != expect_page_count:
                raise AssertionError(f"page_count 异常：{body}")
            image_resp = client.get(body["image_url"], headers=seed_auth)
            assert image_resp.status_code == 200
            validate_frame(image_resp.get_data())
            ack = client.post(
                f"/api/v1/devices/{seed_device}/messages/{expected_id}/ack",
                headers=seed_auth,
                json={"shown_seconds": 30},
            )
            assert ack.status_code == 200, ack.get_json()
            return body

        # 先读女儿信第 1 页（loop=1）
        fetch_and_ack(
            seed_ids[0],
            expect_kind="daughter",
            expect_loop=True,
            expect_title=letters_data[0]["title"],
            expect_page_no=1,
            expect_page_count=first_letter_pages,
        )

        # 中途通过 OSS inbox 同步一条 loop=0 多页长信：应先于女儿信后续页显示，且不丢页/不乱序
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        seed_invite_row = conn.execute(
            "SELECT token FROM invites WHERE device_id = ? AND revoked = 0 "
            "ORDER BY created_at, rowid LIMIT 1",
            (seed_device,),
        ).fetchone()
        conn.close()
        if seed_invite_row is None:
            raise AssertionError("seed 设备缺少投信 invite")
        seed_invite = seed_invite_row["token"]
        loop0_title = "普通长信 · 中途插入"
        loop0_text = (
            "这是一条中途插入的普通长信，用来验证排队优先级。\n\n"
            "普通笔记和 OSS 来信的 loop=0，应该先于还没读完的女儿信显示；"
            "但是它不能打断女儿信的分页顺序，也不能让女儿信丢页。"
            "等这条普通长信的所有页面都显示并确认之后，设备应该继续看到女儿信的下一未读页。"
            "如果中途有更多普通消息，同样按 created_at、rowid 的先后顺序排队显示。\n\n"
            "当爸爸在手机上看到一条新笔记时，也希望它能尽快出现在你的屏幕上。"
            "所以普通消息会排在女儿信前面，但女儿信已经翻到的位置会好好记住，"
            "等普通消息显示完，再接着从下一页继续读，不会重复，也不会漏掉。"
            "这样无论是爸爸临时想对你说的话，还是从 OSS 收件箱同步来的笔记，"
            "都不会被长长的系列信压在后面，你也能随时看到爸爸最新写下的内容。\n\n"
            "—— 测试落款"
        )
        oss_objects = {}
        oss_requests = []
        oss_handler = _make_mock_oss_handler(
            "loop0-ak", "loop0-sk", "loop0-bucket", oss_objects, oss_requests
        )
        oss_server = ThreadingHTTPServer(("127.0.0.1", 0), oss_handler)
        oss_port = oss_server.server_port
        oss_thread = threading.Thread(target=oss_server.serve_forever, daemon=True)
        oss_thread.start()
        saved_oss_env = {
            key: value
            for key, value in os.environ.items()
            if key.startswith(("LOVE_OSS_", "FLASH_OSS_"))
        }
        try:
            for key in list(os.environ):
                if key.startswith(("LOVE_OSS_", "FLASH_OSS_")):
                    os.environ.pop(key, None)
            os.environ["LOVE_OSS_ENV_FILE"] = str(Path(tmp) / "no-oss.env")
            os.environ["LOVE_OSS_ACCESS_KEY_ID"] = "loop0-ak"
            os.environ["LOVE_OSS_ACCESS_KEY_SECRET"] = "loop0-sk"
            os.environ["LOVE_OSS_BUCKET"] = "loop0-bucket"
            os.environ["LOVE_OSS_ENDPOINT"] = f"http://127.0.0.1:{oss_port}"
            os.environ["LOVE_OSS_PREFIX"] = "flash"
            loop0_config = load_oss_config()
            inbox_key = (
                f"flash/love/devices/{seed_device}/inbox/1797940002000-loop0.json"
            )
            oss_objects[inbox_key] = {
                "data": json.dumps(
                    {
                        "id": "loop0-note",
                        "device": seed_device,
                        "title": loop0_title,
                        "from_label": "妈妈",
                        "text": loop0_text,
                        "kind": "note",
                        "created": 1797940002000,
                    },
                    ensure_ascii=False,
                ).encode("utf-8"),
                "last_modified": "2026-12-20T13:00:00.000Z",
            }
            synced = sync_device_inbox(
                tmp, seed_device, config=loop0_config
            )
            if synced["imported"] != 1 or not synced["items"]:
                raise AssertionError(f"OSS 中途长信同步失败：{synced}")
            loop0_ids = synced["items"][0]["message_ids"]
            loop0_pages = len(loop0_ids)
            if loop0_pages < 2:
                raise AssertionError(f"插入的 loop=0 长信应分页为多页：{loop0_pages}")
        finally:
            oss_server.shutdown()
            oss_server.server_close()
            for key in list(os.environ):
                if key.startswith(("LOVE_OSS_", "FLASH_OSS_")):
                    os.environ.pop(key, None)
            os.environ.update(saved_oss_env)
        for index, expected_id in enumerate(loop0_ids, 1):
            fetch_and_ack(
                expected_id,
                expect_kind="note",
                expect_loop=False,
                expect_title=loop0_title,
                expect_page_no=index,
                expect_page_count=loop0_pages,
            )

        # loop=0 长信读完后回到女儿信原来的下一未读页（第 2 页），继续按序读完
        for index in range(2, len(seed_ids) + 1):
            expected_row = seed_rows[index - 1]
            fetch_and_ack(
                seed_ids[index - 1],
                expect_kind="daughter",
                expect_loop=True,
                expect_title=expected_row["title"],
                expect_page_no=int(expected_row["page_no"]),
                expect_page_count=int(expected_row["page_count"]),
            )

        # 最后一页 ack 后，/next 自动重置 loop=1 消息并回到第一页
        resp = client.get(f"/api/v1/devices/{seed_device}/next", headers=seed_auth)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        loop_back = resp.get_json()
        assert loop_back["message_id"] == first_page_id
        assert loop_back["page_no"] == 1 and loop_back["title"] == letters_data[0]["title"]
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        reset_rows = conn.execute(
            "SELECT status, loop, shown_at, acked_at FROM messages WHERE device_id = ?",
            (seed_device,),
        ).fetchall()
        conn.close()
        if any(
            row["loop"] == 1
            and (
                row["status"] != "pending"
                or row["shown_at"] is not None
                or row["acked_at"] is not None
            )
            for row in reset_rows
        ):
            raise AssertionError("loop 重置后 ack/状态未清空")
        if any(row["loop"] == 0 and row["status"] != "acked" for row in reset_rows):
            raise AssertionError("循环重置不应影响 loop=0 普通消息")

        # 循环回到第一页后，新来的 loop=0 短笔记仍优先；女儿信第一页保持未读
        resp = client.post(
            f"/api/v1/invites/{seed_invite}/messages",
            json={"text": "插播一条普通短笔记", "from_label": "妈妈", "kind": "note"},
        )
        assert resp.status_code == 201
        short_note_id = resp.get_json()["message_id"]
        fetch_and_ack(short_note_id, expect_kind="note", expect_loop=False)
        resp = client.get(f"/api/v1/devices/{seed_device}/next", headers=seed_auth)
        assert resp.status_code == 200
        assert resp.get_json()["message_id"] == first_page_id
        assert resp.get_json()["loop"] is True
        notes.append(
            f"排队优先级：loop=0 多页长信插队优先（{loop0_pages} 页）"
            f"→ 回到 loop=1 下一未读页（共 {len(seed_ids)} 页）→ 循环重置回第一页"
        )
        # 普通 loop=0 设备仍为 204，不受循环队列影响
        resp = client.get(f"/api/v1/devices/{device_id}/next", headers=auth)
        assert resp.status_code == 204

        second_run = subprocess.run(
            seed_cmd, capture_output=True, text=True, env=env, timeout=120
        )
        if second_run.returncode != 0:
            raise AssertionError(
                f"seed_letters.py 重复运行失败：{second_run.stderr}\n{second_run.stdout}"
            )
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        new_rows = conn.execute(
            "SELECT id, kind, loop, status FROM messages WHERE device_id = ? "
            "AND (kind = 'daughter' OR loop = 1) "
            "ORDER BY created_at, rowid",
            (seed_device,),
        ).fetchall()
        preserved_loop0 = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE device_id = ? AND loop = 0",
            (seed_device,),
        ).fetchone()[0]
        conn.close()
        if preserved_loop0 != loop0_pages + 1:
            raise AssertionError(
                f"seed 重跑不应删除 loop=0 普通消息：{preserved_loop0} vs {loop0_pages + 1}"
            )
        new_ids = [row["id"] for row in new_rows]
        if len(new_rows) != total_seed_pages:
            raise AssertionError(
                f"seed_letters.py 重复运行导致消息翻倍：{len(new_rows)} vs {total_seed_pages}"
            )
        if set(new_ids) & set(seed_ids):
            raise AssertionError("seed_letters.py 重复运行未清理旧 daughter 消息")
        for old_id in seed_ids:
            if (Path(tmp) / "images" / f"{old_id}.bin").exists():
                raise AssertionError(f"旧点阵文件未清理：{old_id}.bin")
        resp = client.get(f"/api/v1/devices/{seed_device}/next", headers=seed_auth)
        assert resp.status_code == 200
        assert resp.get_json()["message_id"] == new_ids[0]
        resp = client.post(
            f"/api/v1/devices/{seed_device}/messages/{new_ids[0]}/ack",
            headers=seed_auth,
            json={"shown_seconds": 30},
        )
        assert resp.status_code == 200

        # 旧库兼容迁移：缺列旧 messages 表能自动补列且旧数据不崩
        old_dir = Path(tmp) / "old-schema"
        old_dir.mkdir()
        old_conn = sqlite3.connect(str(old_dir / "love.sqlite3"))
        old_conn.executescript(
            """
            CREATE TABLE devices (
                id TEXT PRIMARY KEY,
                token TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE invites (
                token TEXT PRIMARY KEY,
                device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                label TEXT NOT NULL DEFAULT '宝贝',
                revoked INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE messages (
                id TEXT PRIMARY KEY,
                device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                invite_token TEXT,
                from_label TEXT NOT NULL,
                text TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                shown_at TEXT,
                acked_at TEXT
            );
            INSERT INTO devices (id, token, name, created_at)
                VALUES ('860000000000999', 'dev_old', '旧工牌', '2026-01-01T00:00:00Z');
            INSERT INTO invites (token, device_id, label, revoked, created_at)
                VALUES ('inv_old', '860000000000999', '宝贝', 0, '2026-01-01T00:00:00Z');
            INSERT INTO messages (id, device_id, invite_token, from_label, text, status, created_at)
                VALUES ('msg_old', '860000000000999', 'inv_old', '宝贝', '旧消息', 'acked',
                        '2026-01-01T00:00:00Z');
            """
        )
        old_conn.commit()
        old_conn.close()
        create_app(old_dir, seed=False)
        old_conn = sqlite3.connect(str(old_dir / "love.sqlite3"))
        columns = {row[1] for row in old_conn.execute("PRAGMA table_info(messages)")}
        for required in ("kind", "title", "page_no", "page_count", "loop"):
            if required not in columns:
                raise AssertionError(f"旧库迁移缺少列：{required}")
        migrated = old_conn.execute(
            "SELECT kind, title, page_no, page_count, loop FROM messages WHERE id='msg_old'"
        ).fetchone()
        old_conn.close()
        if tuple(migrated) != ("message", "", 1, 1, 0):
            raise AssertionError(f"旧消息迁移默认值异常：{migrated}")

        notes.append(
            f"循环队列（{total_seed_pages} 页）读完最后一页自动回到第一页；"
            "seed_letters.py 幂等重跑不翻倍；旧库迁移通过"
        )
    return notes


@contextmanager
def _isolated_oss_env():
    """避免测试误读宿主机的真实 OSS 配置/密钥。"""
    saved = {
        key: value
        for key, value in os.environ.items()
        if key.startswith(("LOVE_OSS_", "FLASH_OSS_"))
    }
    for key in saved:
        os.environ.pop(key, None)
    with tempfile.TemporaryDirectory(prefix="love-oss-env-") as env_tmp:
        os.environ["LOVE_OSS_ENV_FILE"] = str(Path(env_tmp) / "no-such.env")
        try:
            yield
        finally:
            for key in list(os.environ):
                if key.startswith(("LOVE_OSS_", "FLASH_OSS_")):
                    os.environ.pop(key, None)
            os.environ.update(saved)


def check_oss_inbox() -> list[str]:
    notes: list[str] = []
    test_ak = "test-ak"
    test_sk = "test-sk"
    test_bucket = "love-test-bucket"

    with tempfile.TemporaryDirectory(prefix="love-oss-") as tmp:
        tmp_path = Path(tmp)
        app = create_app(tmp)
        seed = app.config.get("SEED_INFO")
        if not seed:
            raise AssertionError("空数据库没有自动生成示例设备与邀请码")
        device_id = seed["device_id"]
        token = seed["device_token"]
        invite = seed["invite_token"]
        auth = {"Authorization": f"Bearer {token}"}

        # 配置读取：.env（FLASH_* 兼容）、环境变量 fallback、LOVE_* 优先
        env_file = tmp_path / "flash.env"
        env_file.write_text(
            "FLASH_OSS_AK=file-ak\n"
            "FLASH_OSS_SK=file-sk\n"
            "FLASH_OSS_BUCKET=file-bucket\n"
            "FLASH_OSS_ENDPOINT=https://oss-cn-beijing.aliyuncs.com\n"
            "FLASH_OSS_PREFIX=flash\n",
            encoding="utf-8",
        )
        cfg_file = load_oss_config(env_file=str(env_file))
        if not (
            cfg_file["configured"]
            and cfg_file["ak"] == "file-ak"
            and cfg_file["sk"] == "file-sk"
            and cfg_file["bucket"] == "file-bucket"
            and cfg_file["prefix"] == "flash"
        ):
            raise AssertionError(f"Flash oss.env 兼容读取失败：{cfg_file.get('missing')}")

        os.environ["FLASH_OSS_AK"] = "env-ak"
        os.environ["FLASH_OSS_SK"] = "env-sk"
        os.environ["FLASH_OSS_BUCKET"] = "env-bucket"
        os.environ["FLASH_OSS_ENDPOINT"] = "https://oss-cn-beijing.aliyuncs.com"
        os.environ["FLASH_OSS_PREFIX"] = "flash"
        cfg_flash = load_oss_config()
        if not (cfg_flash["configured"] and cfg_flash["ak"] == "env-ak"):
            raise AssertionError("FLASH_OSS_* 环境变量 fallback 失败")
        for key in list(os.environ):
            if key.startswith("FLASH_OSS_"):
                os.environ.pop(key, None)

        class MockOssHandler(BaseHTTPRequestHandler):
            objects: dict[str, dict] = {}
            requests: list[dict] = []
            ak = test_ak
            sk = test_sk
            bucket = test_bucket

            def log_message(self, fmt, *args):  # noqa: A003
                return

            def _send(self, status: int, body: bytes = b"", content_type: str = "application/xml"):
                self.send_response(status)
                if content_type:
                    self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def _check_auth(self, method: str, resource: str, content_type: str = "") -> bool:
                date = self.headers.get("Date", "")
                to_sign = f"{method}\n\n{content_type}\n{date}\n{resource}"
                digest = hmac.new(
                    self.sk.encode("utf-8"), to_sign.encode("utf-8"), hashlib.sha1
                ).digest()
                expected = f"OSS {self.ak}:{base64.b64encode(digest).decode('ascii')}"
                ok = bool(date) and self.headers.get("Authorization") == expected
                MockOssHandler.requests.append(
                    {
                        "method": method,
                        "resource": resource,
                        "auth_ok": ok,
                        "content_type": content_type,
                    }
                )
                if not ok:
                    self._send(
                        403,
                        b"<Error><Code>SignatureDoesNotMatch</Code></Error>",
                    )
                return ok

            def do_GET(self):
                parsed = urlsplit(self.path)
                path = unquote(parsed.path)
                bucket_root = f"/{self.bucket}"
                if path in (bucket_root, bucket_root + "/"):
                    if not self._check_auth("GET", f"/{self.bucket}/"):
                        return
                    query = parse_qs(parsed.query)
                    prefix = query.get("prefix", [""])[0]
                    marker = query.get("marker", [""])[0]
                    try:
                        max_keys = int(query.get("max-keys", ["1000"])[0])
                    except ValueError:
                        max_keys = 1000
                    items = sorted(
                        (
                            (key, meta)
                            for key, meta in MockOssHandler.objects.items()
                            if key.startswith(prefix)
                        ),
                        key=lambda pair: (pair[1]["last_modified"], pair[0]),
                    )
                    if marker:
                        items = [pair for pair in items if pair[0] > marker]
                    truncated = len(items) > max_keys
                    page_items = items[:max_keys]
                    root = ET.Element("ListBucketResult")
                    for key, meta in page_items:
                        contents = ET.SubElement(root, "Contents")
                        ET.SubElement(contents, "Key").text = key
                        ET.SubElement(contents, "LastModified").text = meta["last_modified"]
                        ET.SubElement(contents, "Size").text = str(len(meta["data"]))
                    ET.SubElement(root, "IsTruncated").text = (
                        "true" if truncated else "false"
                    )
                    if truncated and page_items:
                        ET.SubElement(root, "NextMarker").text = page_items[-1][0]
                    self._send(200, ET.tostring(root, encoding="utf-8"))
                    return
                if path.startswith(bucket_root + "/"):
                    key = path[len(bucket_root) + 1 :]
                    if not self._check_auth("GET", f"/{self.bucket}/{key}"):
                        return
                    meta = MockOssHandler.objects.get(key)
                    if meta is None:
                        self._send(404, b"<Error><Code>NoSuchKey</Code></Error>")
                        return
                    self._send(200, meta["data"], "application/json")
                    return
                self._send(404, b"<Error><Code>NotFound</Code></Error>")

            def do_PUT(self):
                parsed = urlsplit(self.path)
                path = unquote(parsed.path)
                bucket_root = f"/{self.bucket}"
                if not path.startswith(bucket_root + "/"):
                    self._send(404, b"<Error><Code>NotFound</Code></Error>")
                    return
                key = path[len(bucket_root) + 1 :]
                try:
                    length = int(self.headers.get("Content-Length", "0") or 0)
                except ValueError:
                    length = 0
                data = self.rfile.read(length)
                content_type = self.headers.get("Content-Type", "")
                if not self._check_auth("PUT", f"/{self.bucket}/{key}", content_type):
                    return
                MockOssHandler.objects[key] = {
                    "data": data,
                    "last_modified": "2026-12-20T10:10:00.000Z",
                }
                self._send(200, b"ok", "text/plain")

        server = ThreadingHTTPServer(("127.0.0.1", 0), MockOssHandler)
        port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        silent_logger = logging.getLogger("love.selftest.oss")
        silent_logger.disabled = True
        silent_logger.propagate = False
        old_logger_disabled = app.logger.disabled
        app.logger.disabled = True
        old_endpoint = os.environ.get("LOVE_OSS_ENDPOINT")
        old_timeout = os.environ.get("LOVE_OSS_TIMEOUT")
        try:
            os.environ["LOVE_OSS_ACCESS_KEY_ID"] = test_ak
            os.environ["LOVE_OSS_ACCESS_KEY_SECRET"] = test_sk
            os.environ["LOVE_OSS_BUCKET"] = test_bucket
            os.environ["LOVE_OSS_ENDPOINT"] = f"http://127.0.0.1:{port}"
            os.environ["LOVE_OSS_PREFIX"] = "flash"
            os.environ["FLASH_OSS_AK"] = "should-not-win"
            cfg = load_oss_config()
            if cfg["ak"] != test_ak or cfg["prefix"] != "flash":
                raise AssertionError("LOVE_OSS_* 未优先于 FLASH_OSS_*")
            os.environ.pop("FLASH_OSS_AK", None)

            prefix = oss_inbox_prefix(cfg, device_id)
            if prefix != f"flash/love/devices/{device_id}/inbox/":
                raise AssertionError(f"OSS inbox prefix 不对：{prefix}")

            long_text = (
                "宝贝，周末快乐！这是通过 OSS 收件箱送来的长信，会自动分页成多屏。\n\n"
                + "写信是很奇妙的，它可以把心里的话留下来，也可以让想念的人读到。"
                "你可以写下今天吃到的好吃的，也可以写下你在学校遇到的朋友。"
                "爸爸会把这些信一封一封收好，等下次见面的时候慢慢讲给你听。"
                "记得好好吃饭，记得早点睡觉，记得抬头看看天上的云。\n\n"
                "爸爸最近也在学习新的东西，遇到不懂的问题就慢慢查资料。"
                "希望你也能把每天遇到的小问题记下来，等我们见面的时候一起想办法。"
                "读书的时候不用急着一下子读完，可以每天读一点，把喜欢的句子记在心里。"
                "等你写完作业，也可以给爸爸画一幅画，或者写一封信，"
                "讲讲你今天最开心的事情，还有明天想去的地方。"
                "\n\n永远爱你的爸爸"
            )
            MockOssHandler.objects = {
                prefix + "1797940000000-note1.json": {
                    "data": json.dumps(
                        {
                            "id": "note1",
                            "device": device_id,
                            "title": "OSS 长文笔记",
                            "from_label": "爸爸",
                            "text": long_text,
                            "kind": "note",
                            "created": 1797940000000,
                        },
                        ensure_ascii=False,
                    ).encode("utf-8"),
                    "last_modified": "2026-12-20T10:00:00.000Z",
                },
                prefix + "1797940000001-bad.json": {
                    "data": b"{this is not json",
                    "last_modified": "2026-12-20T10:00:30.000Z",
                },
                prefix + "1797940000002-note2.json": {
                    "data": json.dumps(
                        {
                            "id": "note2",
                            "device": device_id,
                            "title": "OSS 短笔记",
                            "from_label": "自己",
                            "text": "记得喝水，今天也要好好吃饭。",
                            "kind": "note",
                            "created": 1797940000002,
                        },
                        ensure_ascii=False,
                    ).encode("utf-8"),
                    "last_modified": "2026-12-20T10:02:00.000Z",
                },
                prefix + "1797940000003-wrong-device.json": {
                    "data": json.dumps(
                        {
                            "id": "wrong",
                            "device": "other-device",
                            "title": "设备不匹配",
                            "from_label": "自己",
                            "text": "不应入队",
                            "kind": "note",
                        },
                        ensure_ascii=False,
                    ).encode("utf-8"),
                    "last_modified": "2026-12-20T10:02:30.000Z",
                },
                prefix + "1797940000004-notjson.txt": {
                    "data": b"not a json object",
                    "last_modified": "2026-12-20T10:02:40.000Z",
                },
            }
            MockOssHandler.requests = []

            dry = sync_device_inbox(tmp, device_id, dry_run=True, logger=silent_logger)
            if not dry["dry_run"] or dry["listed"] != 5:
                raise AssertionError(f"OSS dry-run 统计异常：{dry}")
            if [item["key"] for item in dry["would_import"]] != [
                prefix + "1797940000000-note1.json",
                prefix + "1797940000002-note2.json",
            ]:
                raise AssertionError(f"OSS dry-run 待入队对象异常：{dry['would_import']}")
            if dry["skipped"] != 3:
                raise AssertionError(f"OSS dry-run 坏对象跳过数量异常：{dry['skipped']}")
            conn = sqlite3.connect(str(tmp_path / "love.sqlite3"))
            if conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] != 0:
                raise AssertionError("OSS dry-run 不应写入消息")
            if conn.execute("SELECT COUNT(*) FROM oss_imports").fetchone()[0] != 0:
                raise AssertionError("OSS dry-run 不应写入 oss_imports")
            conn.close()

            # /next 自动同步 OSS inbox，并按 LastModified/Key 顺序入队
            client = app.test_client()
            resp = client.get(f"/api/v1/devices/{device_id}/next", headers=auth)
            assert resp.status_code == 200, resp.get_data(as_text=True)
            body = resp.get_json()
            if not (
                body["title"] == "OSS 长文笔记"
                and body["kind"] == "note"
                and body["from_label"] == "爸爸"
                and body["page_no"] == 1
                and body["page_count"] >= 2
            ):
                raise AssertionError(f"OSS 长信 /next 字段异常：{body}")
            image_resp = client.get(body["image_url"], headers=auth)
            assert image_resp.status_code == 200 and len(image_resp.get_data()) == FRAME_BYTES
            validate_frame(image_resp.get_data())

            conn = sqlite3.connect(str(tmp_path / "love.sqlite3"))
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, title, kind, loop, page_no, page_count, from_label "
                "FROM messages WHERE device_id = ? ORDER BY created_at, rowid",
                (device_id,),
            ).fetchall()
            imports = conn.execute(
                "SELECT oss_key, source_id, page_count FROM oss_imports ORDER BY oss_key"
            ).fetchall()
            conn.close()
            long_pages = body["page_count"]
            if len(rows) != long_pages + 1:
                raise AssertionError(f"OSS 同步消息条数异常：{len(rows)} vs {long_pages + 1}")
            if rows[0]["title"] != "OSS 长文笔记" or rows[-1]["title"] != "OSS 短笔记":
                raise AssertionError("OSS 同步入队顺序不对")
            for row in rows:
                if row["kind"] != "note" or row["loop"] != 0:
                    raise AssertionError(f"OSS 同步消息字段异常：{dict(row)}")
            if [row["oss_key"] for row in imports] != [
                prefix + "1797940000000-note1.json",
                prefix + "1797940000002-note2.json",
            ]:
                raise AssertionError("oss_imports 去重记录异常")
            if not MockOssHandler.requests or not all(
                req["auth_ok"] for req in MockOssHandler.requests
            ):
                raise AssertionError("OSS V1 签名校验未通过")
            if not any(
                req["method"] == "GET" and req["resource"] == f"/{test_bucket}/"
                for req in MockOssHandler.requests
            ):
                raise AssertionError("未观察到 ListObjects 请求")

            # 逐页 next -> ack -> 204（loop=0）
            for row in rows:
                resp = client.get(f"/api/v1/devices/{device_id}/next", headers=auth)
                assert resp.status_code == 200
                page = resp.get_json()
                if page["message_id"] != row["id"] or page["page_no"] != row["page_no"]:
                    raise AssertionError("OSS 消息逐页 /next 顺序异常")
                ack = client.post(
                    f"/api/v1/devices/{device_id}/messages/{row['id']}/ack",
                    headers=auth,
                    json={"shown_seconds": 30},
                )
                assert ack.status_code == 200
            resp = client.get(f"/api/v1/devices/{device_id}/next", headers=auth)
            assert resp.status_code == 204

            # 重复 sync 不重复入队
            again = sync_device_inbox(tmp, device_id, logger=silent_logger)
            if not (again["imported"] == 0 and again["already_imported"] == 2 and again["skipped"] == 3):
                raise AssertionError(f"OSS 重复 sync 未去重：{again}")
            conn = sqlite3.connect(str(tmp_path / "love.sqlite3"))
            count_after_repeat = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            conn.close()
            if count_after_repeat != len(rows):
                raise AssertionError("OSS 重复 sync 导致消息重复入队")

            # 新 key 会再次入队
            MockOssHandler.objects[prefix + "1797940000005-note3.json"] = {
                "data": json.dumps(
                    {
                        "id": "note3",
                        "device": device_id,
                        "title": "OSS 新笔记",
                        "from_label": "自己",
                        "text": "新 key 的短笔记",
                        "kind": "note",
                        "created": 1797940000005,
                    },
                    ensure_ascii=False,
                ).encode("utf-8"),
                "last_modified": "2026-12-20T10:03:00.000Z",
            }
            new_sync = sync_device_inbox(tmp, device_id, logger=silent_logger)
            if new_sync["imported"] != 1 or new_sync["already_imported"] != 2:
                raise AssertionError(f"OSS 新 key 再次入队异常：{new_sync}")

            # 手动 CLI：--dry-run 与真实同步
            MockOssHandler.objects[prefix + "1797940000006-cli.json"] = {
                "data": json.dumps(
                    {
                        "id": "note4",
                        "device": device_id,
                        "title": "OSS CLI 笔记",
                        "from_label": "自己",
                        "text": "命令行同步的短笔记",
                        "kind": "note",
                        "created": 1797940000006,
                    },
                    ensure_ascii=False,
                ).encode("utf-8"),
                "last_modified": "2026-12-20T10:04:00.000Z",
            }
            cli_env = _seed_subprocess_env()
            cli_base = [
                sys.executable,
                str(SERVER_DIR / "oss_inbox.py"),
                "--device",
                device_id,
                "--data-dir",
                tmp,
            ]
            dry_run_cli = subprocess.run(
                cli_base + ["--dry-run"],
                capture_output=True,
                text=True,
                env=cli_env,
                timeout=60,
            )
            if dry_run_cli.returncode != 0:
                raise AssertionError(
                    f"oss_inbox.py --dry-run 失败：{dry_run_cli.stderr}\n{dry_run_cli.stdout}"
                )
            if (
                "1797940000006-cli.json" not in dry_run_cli.stdout
                or "待入队" not in dry_run_cli.stdout
            ):
                raise AssertionError(f"oss_inbox.py --dry-run 输出异常：{dry_run_cli.stdout}")
            real_cli = subprocess.run(
                cli_base, capture_output=True, text=True, env=cli_env, timeout=60
            )
            if real_cli.returncode != 0:
                raise AssertionError(
                    f"oss_inbox.py 同步失败：{real_cli.stderr}\n{real_cli.stdout}"
                )
            if "新入队 1 条" not in real_cli.stdout:
                raise AssertionError(f"oss_inbox.py 输出异常：{real_cli.stdout}")

            # 收尾：ack 掉新笔记，验证同步失败不阻塞 /next
            conn = sqlite3.connect(str(tmp_path / "love.sqlite3"))
            conn.row_factory = sqlite3.Row
            pending = conn.execute(
                "SELECT id FROM messages WHERE device_id = ? AND status = 'pending' "
                "ORDER BY created_at, rowid",
                (device_id,),
            ).fetchall()
            conn.close()
            for row in pending:
                resp = client.get(f"/api/v1/devices/{device_id}/next", headers=auth)
                assert resp.status_code == 200
                assert resp.get_json()["message_id"] == row["id"]
                ack = client.post(
                    f"/api/v1/devices/{device_id}/messages/{row['id']}/ack",
                    headers=auth,
                    json={"shown_seconds": 30},
                )
                assert ack.status_code == 200
            resp = client.get(f"/api/v1/devices/{device_id}/next", headers=auth)
            assert resp.status_code == 204

            resp = client.post(
                f"/api/v1/invites/{invite}/messages",
                json={"text": "普通留言不受 OSS 故障影响"},
            )
            assert resp.status_code == 201
            normal_id = resp.get_json()["message_id"]
            os.environ["LOVE_OSS_ENDPOINT"] = "http://127.0.0.1:1"
            os.environ["LOVE_OSS_TIMEOUT"] = "1"
            resp = client.get(f"/api/v1/devices/{device_id}/next", headers=auth)
            assert resp.status_code == 200, resp.get_data(as_text=True)
            assert resp.get_json()["message_id"] == normal_id
            assert resp.get_json()["text"] == "普通留言不受 OSS 故障影响"
            ack = client.post(
                f"/api/v1/devices/{device_id}/messages/{normal_id}/ack",
                headers=auth,
                json={"shown_seconds": 30},
            )
            assert ack.status_code == 200
            resp = client.get(f"/api/v1/devices/{device_id}/next", headers=auth)
            assert resp.status_code == 204
            os.environ["LOVE_OSS_ENDPOINT"] = f"http://127.0.0.1:{port}"
            if old_timeout is None:
                os.environ.pop("LOVE_OSS_TIMEOUT", None)
            else:
                os.environ["LOVE_OSS_TIMEOUT"] = old_timeout

            # 可选：upload_letters_to_oss.py 上传 11 封 JSON 到 OSS inbox 格式
            upload_json = tmp_path / "upload_letters.json"
            upload_letters = [
                {
                    "order": 1,
                    "title": "批量信件 · 上传测试一",
                    "from_label": "爸爸",
                    "text": "宝贝，你好！这是通过上传脚本放入 OSS 的第一封信。",
                },
                {
                    "order": 2,
                    "title": "批量信件 · 上传测试二",
                    "from_label": "爸爸",
                    "text": "宝贝，周末快乐！这是通过上传脚本放入 OSS 的第二封信。",
                },
            ]
            upload_json.write_text(
                json.dumps(upload_letters, ensure_ascii=False), encoding="utf-8"
            )
            upload_env = _seed_subprocess_env()
            upload_device = "860000000000888"
            upload_resp = subprocess.run(
                [
                    sys.executable,
                    str(SERVER_DIR / "upload_letters_to_oss.py"),
                    "--device",
                    upload_device,
                    "--json",
                    str(upload_json),
                    "--prefix",
                    "flash",
                ],
                capture_output=True,
                text=True,
                env=upload_env,
                timeout=60,
            )
            if upload_resp.returncode != 0:
                raise AssertionError(
                    f"upload_letters_to_oss.py 失败：{upload_resp.stderr}\n{upload_resp.stdout}"
                )
            if test_ak in upload_resp.stdout or test_sk in upload_resp.stdout:
                raise AssertionError("upload_letters_to_oss.py 打印了密钥")
            upload_keys = sorted(
                key
                for key in MockOssHandler.objects
                if key.startswith(f"flash/love/devices/{upload_device}/inbox/")
            )
            if len(upload_keys) != 2:
                raise AssertionError(f"上传到 OSS 的对象数量异常：{upload_keys}")
            payloads = [
                json.loads(MockOssHandler.objects[key]["data"].decode("utf-8"))
                for key in upload_keys
            ]
            if [item["title"] for item in payloads] != [
                item["title"] for item in upload_letters
            ]:
                raise AssertionError("上传脚本生成的信件顺序/标题异常")
            for payload, expected in zip(payloads, upload_letters):
                if not (
                    payload["device"] == upload_device
                    and payload["kind"] == "daughter"
                    and payload["from_label"] == "爸爸"
                    and payload["text"]
                    and isinstance(payload["id"], str)
                    and isinstance(payload["created"], int)
                ):
                    raise AssertionError(f"上传 inbox JSON 字段异常：{payload}")
            if not any(
                req["method"] == "PUT" and req["auth_ok"]
                for req in MockOssHandler.requests
            ):
                raise AssertionError("上传脚本 PUT V1 签名校验未通过")

            notes.append(
                "OSS inbox：V1 签名 List/Get/Put、dry-run、/next 自动同步并分页入队、"
                "重复 sync 去重、新 key 再入队、坏 JSON 跳过、同步失败不阻塞 /next、"
                "oss_inbox.py CLI 与 upload_letters_to_oss.py 全部通过"
            )
        finally:
            server.shutdown()
            server.server_close()
            app.logger.disabled = old_logger_disabled
            if old_endpoint is None:
                os.environ.pop("LOVE_OSS_ENDPOINT", None)
            else:
                os.environ["LOVE_OSS_ENDPOINT"] = old_endpoint
            if old_timeout is None:
                os.environ.pop("LOVE_OSS_TIMEOUT", None)
            else:
                os.environ["LOVE_OSS_TIMEOUT"] = old_timeout
    return notes


def _make_mock_oss_handler(ak, sk, bucket, objects, requests):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # noqa: A003
            return

        def _send(self, status, body=b"", content_type="application/xml"):
            self.send_response(status)
            if content_type:
                self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _check_auth(self, method, resource, content_type=""):
            date = self.headers.get("Date", "")
            to_sign = f"{method}\n\n{content_type}\n{date}\n{resource}"
            digest = hmac.new(
                sk.encode("utf-8"), to_sign.encode("utf-8"), hashlib.sha1
            ).digest()
            expected = f"OSS {ak}:{base64.b64encode(digest).decode('ascii')}"
            ok = bool(date) and self.headers.get("Authorization") == expected
            requests.append(
                {
                    "method": method,
                    "resource": resource,
                    "auth_ok": ok,
                    "content_type": content_type,
                }
            )
            if not ok:
                self._send(403, b"<Error><Code>SignatureDoesNotMatch</Code></Error>")
            return ok

        def do_GET(self):
            parsed = urlsplit(self.path)
            path = unquote(parsed.path)
            bucket_root = f"/{bucket}"
            if path in (bucket_root, bucket_root + "/"):
                if not self._check_auth("GET", f"/{bucket}/"):
                    return
                query = parse_qs(parsed.query)
                prefix = query.get("prefix", [""])[0]
                items = sorted(
                    (
                        (key, meta)
                        for key, meta in objects.items()
                        if key.startswith(prefix)
                    ),
                    key=lambda pair: (pair[1].get("last_modified", ""), pair[0]),
                )
                root = ET.Element("ListBucketResult")
                for key, meta in items:
                    contents = ET.SubElement(root, "Contents")
                    ET.SubElement(contents, "Key").text = key
                    ET.SubElement(contents, "LastModified").text = meta.get(
                        "last_modified", ""
                    )
                    ET.SubElement(contents, "Size").text = str(len(meta["data"]))
                ET.SubElement(root, "IsTruncated").text = "false"
                self._send(200, ET.tostring(root, encoding="utf-8"))
                return
            if path.startswith(bucket_root + "/"):
                key = path[len(bucket_root) + 1 :]
                if not self._check_auth("GET", f"/{bucket}/{key}"):
                    return
                meta = objects.get(key)
                if meta is None:
                    self._send(404, b"<Error><Code>NoSuchKey</Code></Error>")
                    return
                content_type = (
                    "application/json"
                    if key.endswith(".json")
                    else "application/octet-stream"
                )
                self._send(200, meta["data"], content_type)
                return
            self._send(404, b"<Error><Code>NotFound</Code></Error>")

        def do_PUT(self):
            parsed = urlsplit(self.path)
            path = unquote(parsed.path)
            bucket_root = f"/{bucket}"
            if not path.startswith(bucket_root + "/"):
                self._send(404, b"<Error><Code>NotFound</Code></Error>")
                return
            key = path[len(bucket_root) + 1 :]
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                length = 0
            data = self.rfile.read(length)
            content_type = self.headers.get("Content-Type", "")
            if not self._check_auth("PUT", f"/{bucket}/{key}", content_type):
                return
            objects[key] = {
                "data": data,
                "last_modified": "2026-12-20T11:00:00.000Z",
            }
            self._send(200, b"ok", "text/plain")

        def do_DELETE(self):
            parsed = urlsplit(self.path)
            path = unquote(parsed.path)
            bucket_root = f"/{bucket}"
            if not path.startswith(bucket_root + "/"):
                self._send(404, b"<Error><Code>NotFound</Code></Error>")
                return
            key = path[len(bucket_root) + 1 :]
            if not self._check_auth("DELETE", f"/{bucket}/{key}", ""):
                return
            objects.pop(key, None)
            self._send(204, b"", "")

    return Handler


def _verify_presign(url, config, key):
    parsed = urlsplit(url)
    if parsed.scheme != "https":
        raise AssertionError(f"预签名 URL 不是 https：{url}")
    query = parse_qs(parsed.query)
    if query.get("OSSAccessKeyId") != [config["ak"]]:
        raise AssertionError(f"预签名 URL OSSAccessKeyId 异常：{url}")
    if "Expires" not in query or "Signature" not in query:
        raise AssertionError(f"预签名 URL 缺少 Expires/Signature：{url}")
    expires = int(query["Expires"][0])
    if expires <= int(time.time()):
        raise AssertionError(f"预签名 URL 已过期：{expires}")
    to_sign = f"GET\n\n\n{expires}\n/{config['bucket']}/{key}"
    expected = base64.b64encode(
        hmac.new(
            config["sk"].encode("utf-8"), to_sign.encode("utf-8"), hashlib.sha1
        ).digest()
    ).decode("ascii")
    if query["Signature"][0] != expected:
        raise AssertionError(f"预签名 URL 签名不匹配：{url}")
    if not unquote(parsed.path).endswith("/" + key):
        raise AssertionError(f"预签名 URL key 路径异常：{url}")
    return expires


def check_oss_outbox() -> list[str]:
    notes: list[str] = []
    test_ak = "outbox-ak"
    test_sk = "outbox-sk"
    test_bucket = "love-outbox-bucket"
    silent_logger = logging.getLogger("love.selftest.outbox")
    silent_logger.disabled = True
    silent_logger.propagate = False
    with tempfile.TemporaryDirectory(prefix="love-outbox-") as tmp:
        tmp_path = Path(tmp)
        app = create_app(tmp)
        seed = app.config.get("SEED_INFO")
        if not seed:
            raise AssertionError("空数据库没有自动生成示例设备与邀请码")
        device_id = seed["device_id"]
        token = seed["device_token"]
        invite = seed["invite_token"]
        auth = {"Authorization": f"Bearer {token}"}
        client = app.test_client()

        loop_paragraph = (
            "宝贝，你好！这是用于测试 OSS 直读发布页的循环信件内容，"
            "爸爸想告诉你，无论你在哪里，爸爸都会陪着你。"
            "记得好好吃饭，记得早点睡觉，记得抬头看看天上的云。"
            "生活里会有很多有趣的小事，也会有让你难过的时候，"
            "这些都可以慢慢讲给爸爸听。"
        )
        loop_text = "\n\n".join([loop_paragraph] * 6) + "\n\n爱你的爸爸"
        loop_letters = [
            {
                "order": 1,
                "title": "测试信 · 循环第一封",
                "from_label": "爸爸",
                "text": loop_text,
            },
            {
                "order": 2,
                "title": "测试信 · 循环第二封",
                "from_label": "爸爸",
                "text": loop_text,
            },
        ]
        letters_json = tmp_path / "loop_letters.json"
        letters_json.write_text(
            json.dumps(loop_letters, ensure_ascii=False), encoding="utf-8"
        )
        seed_env = _seed_subprocess_env()
        seed_resp = subprocess.run(
            [
                sys.executable,
                str(SERVER_DIR / "seed_letters.py"),
                "--json",
                str(letters_json),
                "--device",
                device_id,
                "--name",
                "测试工牌",
                "--label",
                "爸爸",
                "--data-dir",
                tmp,
            ],
            capture_output=True,
            text=True,
            env=seed_env,
            timeout=120,
        )
        if seed_resp.returncode != 0:
            raise AssertionError(
                f"outbox 测试 seed 失败：{seed_resp.stderr}\n{seed_resp.stdout}"
            )

        long_note_text = "\n\n".join(
            [
                "爸爸在手机上记下一条普通长笔记，希望它能通过 OSS 直读模式尽快显示出来。",
                "这条笔记会先由本机守护进程从 OSS inbox 同步入队，再渲染成多屏点阵页面，"
                "发布到 OSS outbox 的 manifest 里。",
                "设备只要拿着 outbox 的长期预签名 MANIFEST_URL，就可以自己读取 manifest "
                "并下载对应页面的预签名 URL，不需要公网服务器。",
                "普通笔记使用单调递增的 seq 编号，设备记录 last_seq/max_seen_seq 后就不会重复显示；"
                "没有新的普通笔记时自动轮询保持当前画面，手动侧键可循环最近 10 封队列。",
                "每次发布都会按整封信保留最近 10 封新信环形队列，旧信从 manifest 中裁剪掉，"
                "同时保持 seq 依然单调递增、多页长信不被截断。",
                "这条测试笔记还会检查第一页、第二页的标题、落款和页码字段是否完整。",
            ]
        )
        db_path = tmp_path / "love.sqlite3"
        # 超过一页的新信通过 OSS inbox（note 允许分页）同步入队
        sync_objects: dict[str, dict] = {}
        sync_requests: list[dict] = []
        sync_handler = _make_mock_oss_handler(
            test_ak, test_sk, test_bucket, sync_objects, sync_requests
        )
        sync_server = ThreadingHTTPServer(("127.0.0.1", 0), sync_handler)
        sync_port = sync_server.server_port
        threading.Thread(target=sync_server.serve_forever, daemon=True).start()
        saved_sync_env = {
            key: value
            for key, value in os.environ.items()
            if key.startswith(("LOVE_OSS_", "FLASH_OSS_"))
        }
        try:
            for key in list(os.environ):
                if key.startswith(("LOVE_OSS_", "FLASH_OSS_")):
                    os.environ.pop(key, None)
            os.environ["LOVE_OSS_ENV_FILE"] = str(tmp_path / "no-oss.env")
            os.environ["LOVE_OSS_ACCESS_KEY_ID"] = test_ak
            os.environ["LOVE_OSS_ACCESS_KEY_SECRET"] = test_sk
            os.environ["LOVE_OSS_BUCKET"] = test_bucket
            os.environ["LOVE_OSS_ENDPOINT"] = f"http://127.0.0.1:{sync_port}"
            os.environ["LOVE_OSS_PREFIX"] = "flash"
            sync_config = load_oss_config()
            long_key = (
                f"flash/love/devices/{device_id}/inbox/1797940003000-longnote.json"
            )
            sync_objects[long_key] = {
                "data": json.dumps(
                    {
                        "id": "long-note",
                        "device": device_id,
                        "title": "本地长笔记",
                        "from_label": "妈妈",
                        "text": long_note_text,
                        "kind": "note",
                        "created": 1797940003000,
                    },
                    ensure_ascii=False,
                ).encode("utf-8"),
                "last_modified": "2026-12-20T13:30:00.000Z",
            }
            sync_result = sync_device_inbox(
                tmp, device_id, config=sync_config, logger=silent_logger
            )
            if sync_result["imported"] != 1 or not sync_result["items"]:
                raise AssertionError(f"outbox 长笔记 OSS 同步失败：{sync_result}")
            long_note_ids = sync_result["items"][0]["message_ids"]
            long_note_pages = len(long_note_ids)
            if long_note_pages < 2:
                raise AssertionError(f"outbox 长笔记应分页为多页：{long_note_pages}")
        finally:
            sync_server.shutdown()
            sync_server.server_close()
            for key in list(os.environ):
                if key.startswith(("LOVE_OSS_", "FLASH_OSS_")):
                    os.environ.pop(key, None)
            os.environ.update(saved_sync_env)
        resp = client.post(
            f"/api/v1/invites/{invite}/messages",
            json={
                "text": "普通短笔记",
                "from_label": "妈妈",
                "title": "本地短笔记",
                "kind": "note",
            },
        )
        assert resp.status_code == 201, resp.get_json()
        short_note = resp.get_json()

        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        loop_rows = conn.execute(
            "SELECT id, title, from_label, page_no, page_count FROM messages "
            "WHERE device_id = ? AND loop = 1 ORDER BY created_at, rowid",
            (device_id,),
        ).fetchall()
        inbox_rows = conn.execute(
            "SELECT id, title, from_label, page_no, page_count FROM messages "
            "WHERE device_id = ? AND loop = 0 ORDER BY created_at, rowid",
            (device_id,),
        ).fetchall()
        conn.close()
        if len(loop_rows) < 2:
            raise AssertionError(f"outbox 测试循环信件页数过少：{len(loop_rows)}")
        if len(inbox_rows) != long_note_pages + 1:
            raise AssertionError(f"outbox 普通来信页数异常：{len(inbox_rows)}")

        objects: dict[str, dict] = {}
        requests: list[dict] = []
        handler = _make_mock_oss_handler(
            test_ak, test_sk, test_bucket, objects, requests
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            os.environ["LOVE_OSS_ACCESS_KEY_ID"] = test_ak
            os.environ["LOVE_OSS_ACCESS_KEY_SECRET"] = test_sk
            os.environ["LOVE_OSS_BUCKET"] = test_bucket
            os.environ["LOVE_OSS_ENDPOINT"] = f"http://127.0.0.1:{port}"
            os.environ["LOVE_OSS_PREFIX"] = "flash"
            config = load_oss_config()
            if not config.get("configured"):
                raise AssertionError(f"outbox 测试 OSS 配置未生效：{config.get('missing')}")

            # presign_get_url：HTTPS、Expires、Signature、虚拟主机风格
            now = int(time.time())
            manifest_key = f"flash/love/devices/{device_id}/outbox/manifest.json"
            presigned = presign_get_url(config, manifest_key, 3600)
            expires = _verify_presign(presigned, config, manifest_key)
            if not (now + 3590 <= expires <= now + 3620):
                raise AssertionError(f"预签名 URL Expires 异常：{expires}")
            default_presigned = presign_get_url(config, "a b/test.json")
            default_expires = _verify_presign(
                default_presigned, config, "a b/test.json"
            )
            if default_expires < now + 3650 * 86400 - 3600:
                raise AssertionError(f"默认预签名有效期不足 10 年：{default_expires}")
            if " " in default_presigned:
                raise AssertionError("预签名 URL 未正确编码空格")
            vhost_config = dict(
                config,
                endpoint="https://oss-cn-beijing.aliyuncs.com",
                path_style=False,
                bucket="example-bucket",
            )
            vhost_url = presign_get_url(vhost_config, "flash/x.json", 60)
            if not vhost_url.startswith(
                "https://example-bucket.oss-cn-beijing.aliyuncs.com/"
            ):
                raise AssertionError(f"虚拟主机风格预签名 URL 异常：{vhost_url}")
            _verify_presign(vhost_url, vhost_config, "flash/x.json")
            try:
                presign_get_url(config, manifest_key, 0)
            except ValueError:
                pass
            else:
                raise AssertionError("expires_seconds<=0 未被拒绝")

            # publish：pages + manifest + 预签名 URL
            published = publish_device(tmp, device_id, config=config, expires_days=3650)
            if manifest_key not in objects:
                raise AssertionError("publish 未上传 manifest.json")
            manifest = json.loads(objects[manifest_key]["data"].decode("utf-8"))
            if published["manifest"] != manifest:
                raise AssertionError("publish 返回的 manifest 与 OSS 内容不一致")
            if not (
                manifest["version"] == 1
                and manifest["device_id"] == device_id
                and isinstance(manifest["generated_at"], str)
                and manifest["generated_at"]
            ):
                raise AssertionError(f"manifest 基础字段异常：{manifest}")
            if manifest["loop"] != []:
                raise AssertionError(
                    "默认 publish 不应发布历史 loop 队列，manifest.loop 应为空"
                )
            for row in loop_rows:
                loop_page_key = (
                    f"flash/love/devices/{device_id}/outbox/pages/{row['id']}.bin"
                )
                if loop_page_key in objects:
                    raise AssertionError(
                        f"默认 publish 不应上传历史循环信页面：{loop_page_key}"
                    )
            if [item["id"] for item in manifest["inbox"]] != [
                row["id"] for row in inbox_rows
            ]:
                raise AssertionError("manifest.inbox 顺序或内容异常")
            if published["loop_pages"] != 0 or published["inbox_pages"] != len(inbox_rows):
                raise AssertionError(f"publish 统计异常：{published}")
            if published["pages_uploaded"] != len(inbox_rows):
                raise AssertionError("publish 上传 pages 数量异常")
            if published.get("include_loop") is not False:
                raise AssertionError("publish 默认 include_loop 应为 False")
            if not published["manifest_url"].startswith("https://"):
                raise AssertionError("manifest_url 不是 HTTPS")
            manifest_expires = _verify_presign(
                published["manifest_url"], config, manifest_key
            )
            if manifest_expires < now + 3650 * 86400 - 3600:
                raise AssertionError("manifest_url 有效期不足")
            seqs = [item["seq"] for item in manifest["inbox"]]
            if (
                len(set(seqs)) != len(seqs)
                or seqs != sorted(seqs)
                or any(seq <= 0 for seq in seqs)
            ):
                raise AssertionError(f"inbox seq 不符合单调递增：{seqs}")
            for item, row in zip(manifest["inbox"], inbox_rows):
                if not (
                    isinstance(item["seq"], int)
                    and item["title"] == row["title"]
                    and item["from_label"] == row["from_label"]
                    and item["page_no"] == row["page_no"]
                    and item["page_count"] == row["page_count"]
                ):
                    raise AssertionError(f"inbox page 字段异常：{item} vs {dict(row)}")
                page_key = f"flash/love/devices/{device_id}/outbox/pages/{item['id']}.bin"
                _verify_presign(item["url"], config, page_key)
                if page_key not in objects:
                    raise AssertionError(f"缺少 outbox page：{page_key}")
                validate_frame(objects[page_key]["data"])
            if not requests or not all(req["auth_ok"] for req in requests):
                raise AssertionError("publish PUT V1 签名校验未通过")

            # 重复 publish 幂等：对象 key、manifest 结构、inbox seq 均稳定
            keys_before = set(objects)
            seq_before = {item["id"]: item["seq"] for item in manifest["inbox"]}
            published2 = publish_device(tmp, device_id, config=config, expires_days=3650)
            manifest2 = json.loads(objects[manifest_key]["data"].decode("utf-8"))
            if set(objects) != keys_before:
                raise AssertionError("重复 publish 产生了多余对象 key")
            if [item["id"] for item in manifest2["loop"]] != [
                item["id"] for item in manifest["loop"]
            ]:
                raise AssertionError("重复 publish 后 loop 顺序变化")
            if {item["id"]: item["seq"] for item in manifest2["inbox"]} != seq_before:
                raise AssertionError("重复 publish 后 inbox seq 不稳定")
            if published2["pages_uploaded"] != published["pages_uploaded"]:
                raise AssertionError("重复 publish 上传数量变化")

            # 点阵缺失时自动重新渲染并写回
            missing_ids = [inbox_rows[0]["id"], inbox_rows[-1]["id"]]
            for message_id in missing_ids:
                (Path(tmp) / "images" / f"{message_id}.bin").unlink()
            publish_device(
                tmp, device_id, config=config, expires_days=3650, logger=silent_logger
            )
            for message_id in missing_ids:
                bin_path = Path(tmp) / "images" / f"{message_id}.bin"
                if not bin_path.is_file() or bin_path.stat().st_size != FRAME_BYTES:
                    raise AssertionError(f"缺失点阵未重新渲染写回：{bin_path}")
                page_key = f"flash/love/devices/{device_id}/outbox/pages/{message_id}.bin"
                if page_key not in objects or len(objects[page_key]["data"]) != FRAME_BYTES:
                    raise AssertionError(f"重新渲染的页面未上传：{page_key}")
                validate_frame(objects[page_key]["data"])

            # 最近 10 封新信环形队列：先追加 9 封单页新信（连原有 2 封共 11 封），
            # 再经 OSS inbox 同步 1 封多页长信（共 12 封），manifest 应只保留最近 10 封，
            # 整封保留多页长信的全部分页，并按原 seq 升序排列。
            ring_single_titles = [f"环形单页 {index}" for index in range(9)]
            for index, title in enumerate(ring_single_titles):
                resp = client.post(
                    f"/api/v1/invites/{invite}/messages",
                    json={
                        "text": f"环形队列单页新信 {index}",
                        "title": title,
                        "from_label": "妈妈",
                        "kind": "note",
                    },
                )
                assert resp.status_code == 201, resp.get_json()
            ring_long_title = "环形多页长信"
            ring_long_text = "\n\n".join(
                [
                    "这是一封进入最近 10 封环形队列的多页长信，用于确认按信裁剪时"
                    "不会把一封超过 150 字的多页信截掉一半。",
                    "服务端会先按批次把同一封信的所有页聚在一起，再按入队顺序保留"
                    "最近 10 封新信的全部分页，旧的整封信从 manifest 中剔除。",
                    "所以 manifest.inbox 里这封信的每一页都应该连续出现，"
                    "页码从 1 到 N 完整无缺，标题和来源保持一致，seq 保持单调递增。",
                    "即使后来新的信把最旧的一封挤出去，这封多页信只要还在最近 10 封里，"
                    "它的所有分页也必须完整保留，不能出现只留前一页或后一页的情况。",
                    "设备端手动短按侧键会按 seq 顺序一页一页翻过这封多页信，"
                    "翻到队列末尾后回到第一页循环；自动轮询仍只推送真正未读的新信。",
                    "这封长信的正文需要足够长，确保实际渲染结果至少分成两页，"
                    "从而让“整封保留全部分页”的断言有真实意义。",
                    "如果这条断言失败，请检查 publish_oss.py 是否误按页数或旧上限裁剪，"
                    "而不是按最近 10 封新信为单位保留整封信。",
                    "—— 环形队列测试落款",
                ]
            )
            ring_long_key = (
                f"flash/love/devices/{device_id}/inbox/1797940009000-ringlong.json"
            )
            objects[ring_long_key] = {
                "data": json.dumps(
                    {
                        "id": "ring-long",
                        "device": device_id,
                        "title": ring_long_title,
                        "from_label": "爸爸",
                        "text": ring_long_text,
                        "kind": "note",
                        "created": 1797940009000,
                    },
                    ensure_ascii=False,
                ).encode("utf-8"),
                "last_modified": "2026-12-20T14:00:00.000Z",
            }
            ring_sync = sync_device_inbox(
                tmp, device_id, config=config, logger=silent_logger
            )
            if ring_sync["imported"] != 1 or not ring_sync["items"]:
                raise AssertionError(f"环形队列多页长信 OSS 同步失败：{ring_sync}")
            ring_long_pages = len(ring_sync["items"][0]["message_ids"])
            if ring_long_pages < 2:
                raise AssertionError(
                    f"环形队列多页长信应至少分页为 2 页：{ring_long_pages}"
                )

            trimmed = publish_device(tmp, device_id, config=config, expires_days=3650)
            manifest3 = json.loads(objects[manifest_key]["data"].decode("utf-8"))
            expected_titles3 = ring_single_titles + [ring_long_title] * ring_long_pages
            got_titles3 = [item["title"] for item in manifest3["inbox"]]
            if got_titles3 != expected_titles3:
                raise AssertionError(
                    f"12 封新信后 manifest.inbox 未按最近 10 封整封保留：{got_titles3}"
                )
            if manifest3["loop"] != []:
                raise AssertionError("裁剪 inbox 后 manifest.loop 仍应为空")
            if trimmed["inbox_kept_notes"] != 10:
                raise AssertionError(
                    f"环形队列应保留 10 封新信：{trimmed['inbox_kept_notes']}"
                )
            if trimmed.get("max_letters") != 10:
                raise AssertionError(f"publish 未报告默认 max_letters=10：{trimmed}")
            expected_trimmed_pages = long_note_pages + 1
            if trimmed["inbox_trimmed_pages"] != expected_trimmed_pages:
                raise AssertionError(
                    f"环形队列裁剪页数异常：{trimmed['inbox_trimmed_pages']} "
                    f"vs {expected_trimmed_pages}"
                )
            seqs3 = [item["seq"] for item in manifest3["inbox"]]
            if seqs3 != sorted(seqs3) or len(set(seqs3)) != len(seqs3):
                raise AssertionError("裁剪后 inbox seq 不单调")
            if any(title in got_titles3 for title in ("本地长笔记", "本地短笔记")):
                raise AssertionError("环形队列裁剪未剔除最旧的整封信")
            long_items = [it for it in manifest3["inbox"] if it["title"] == ring_long_title]
            if [it["page_no"] for it in long_items] != list(range(1, ring_long_pages + 1)):
                raise AssertionError("环形队列多页长信分页不完整")
            if any(it["page_count"] != ring_long_pages for it in long_items):
                raise AssertionError("环形队列多页长信 page_count 不完整")
            for item in long_items:
                page_key = f"flash/love/devices/{device_id}/outbox/pages/{item['id']}.bin"
                if page_key not in objects:
                    raise AssertionError(f"环形队列多页长信缺少页面：{page_key}")
                validate_frame(objects[page_key]["data"])
            max_seq_before = max(seqs3)

            # 再来一封新信：挤掉当前最旧的一封（环形单页 0），其余保持顺序与 seq 单调。
            resp = client.post(
                f"/api/v1/invites/{invite}/messages",
                json={
                    "text": "环形队列最新到来的一封信",
                    "title": "环形新信",
                    "from_label": "妈妈",
                    "kind": "note",
                },
            )
            assert resp.status_code == 201
            trimmed2 = publish_device(tmp, device_id, config=config, expires_days=3650)
            manifest4 = json.loads(objects[manifest_key]["data"].decode("utf-8"))
            expected_titles4 = (
                ring_single_titles[1:]
                + [ring_long_title] * ring_long_pages
                + ["环形新信"]
            )
            got_titles4 = [item["title"] for item in manifest4["inbox"]]
            if got_titles4 != expected_titles4:
                raise AssertionError(f"新信到来未正确挤掉最旧一封：{got_titles4}")
            seqs4 = [item["seq"] for item in manifest4["inbox"]]
            if len(seqs4) != 8 + ring_long_pages + 1 or seqs4 != sorted(seqs4):
                raise AssertionError("环形队列挤旧后 inbox 长度或 seq 异常")
            if max(seqs4) <= max_seq_before:
                raise AssertionError("裁剪后新增笔记 seq 未保持递增")
            if trimmed2["inbox_kept_notes"] != 10:
                raise AssertionError("新信挤旧后应仍只保留 10 封新信")
            if trimmed2["pages_uploaded"] < 8 + ring_long_pages + 1:
                raise AssertionError("环形队列新信发布未上传保留页面")

            # 重复 publish 幂等（环形队列裁剪状态也稳定）
            seqs4_before = {item["id"]: item["seq"] for item in manifest4["inbox"]}
            keys_before4 = set(objects)
            publish_device(tmp, device_id, config=config, expires_days=3650)
            manifest4b = json.loads(objects[manifest_key]["data"].decode("utf-8"))
            if {item["id"]: item["seq"] for item in manifest4b["inbox"]} != seqs4_before:
                raise AssertionError("环形队列重复 publish 后 inbox seq 变化")
            if set(objects) != keys_before4:
                raise AssertionError("环形队列重复 publish 产生了多余对象")

            # --max-letters / max_letters 参数：可配置最近 N 封，且仍整封保留多页
            custom = publish_device(
                tmp, device_id, config=config, expires_days=3650, max_letters=3
            )
            manifest_custom = json.loads(objects[manifest_key]["data"].decode("utf-8"))
            expected_custom_titles = (
                [ring_single_titles[-1]]
                + [ring_long_title] * ring_long_pages
                + ["环形新信"]
            )
            if [item["title"] for item in manifest_custom["inbox"]] != expected_custom_titles:
                raise AssertionError(
                    f"max_letters=3 裁剪异常：{[i['title'] for i in manifest_custom['inbox']]}"
                )
            if custom["inbox_kept_notes"] != 3 or custom["max_letters"] != 3:
                raise AssertionError(f"max_letters=3 统计异常：{custom}")
            try:
                publish_device(
                    tmp, device_id, config=config, expires_days=3650, max_letters=0
                )
            except ValueError:
                pass
            else:
                raise AssertionError("max_letters=0 未被拒绝")

            cli_publish_env = _seed_subprocess_env()
            cli_publish = subprocess.run(
                [
                    sys.executable,
                    str(SERVER_DIR / "publish_oss.py"),
                    "--device",
                    device_id,
                    "--data-dir",
                    tmp,
                    "--max-letters",
                    "2",
                ],
                capture_output=True,
                text=True,
                env=cli_publish_env,
                timeout=120,
            )
            if cli_publish.returncode != 0:
                raise AssertionError(
                    f"publish_oss.py --max-letters 2 失败："
                    f"{cli_publish.stderr}\n{cli_publish.stdout}"
                )
            if "MANIFEST_URL=https://" not in cli_publish.stdout:
                raise AssertionError(f"publish_oss.py 输出异常：{cli_publish.stdout}")
            manifest_cli = json.loads(objects[manifest_key]["data"].decode("utf-8"))
            expected_cli_titles = [ring_long_title] * ring_long_pages + ["环形新信"]
            if [item["title"] for item in manifest_cli["inbox"]] != expected_cli_titles:
                raise AssertionError(
                    f"publish_oss.py --max-letters 2 裁剪异常："
                    f"{[i['title'] for i in manifest_cli['inbox']]}"
                )
            # 恢复默认 10 封环形队列 manifest，便于后续断言与守护进程测试
            publish_device(tmp, device_id, config=config, expires_days=3650)
            manifest_restored = json.loads(objects[manifest_key]["data"].decode("utf-8"))
            if len(manifest_restored["inbox"]) != 8 + ring_long_pages + 1:
                raise AssertionError("恢复默认环形队列 manifest 失败")
            max_seq_before = max(item["seq"] for item in manifest_restored["inbox"])

            # 再投一封新信确认裁剪后 seq 仍持续递增（保留最近 10 封）
            resp = client.post(
                f"/api/v1/invites/{invite}/messages",
                json={
                    "text": "环形队列继续新增的新信",
                    "title": "环形续增新信",
                    "from_label": "妈妈",
                    "kind": "note",
                },
            )
            assert resp.status_code == 201
            trimmed3 = publish_device(tmp, device_id, config=config, expires_days=3650)
            manifest5 = json.loads(objects[manifest_key]["data"].decode("utf-8"))
            seqs5 = [item["seq"] for item in manifest5["inbox"]]
            if len(seqs5) != 8 + ring_long_pages + 1 or seqs5 != sorted(seqs5):
                raise AssertionError("裁剪后新增笔记导致环形队列 inbox 异常")
            if max(seqs5) <= max_seq_before:
                raise AssertionError("裁剪后新增笔记 seq 未保持递增")
            if "环形续增新信" not in [item["title"] for item in manifest5["inbox"]]:
                raise AssertionError("裁剪后新笔记未进入 manifest")
            if "环形单页 1" in [item["title"] for item in manifest5["inbox"]]:
                raise AssertionError("裁剪后新笔记未挤掉最旧一封")
            if trimmed3["inbox_kept_notes"] != 10:
                raise AssertionError("环形队列续增后应仍保留 10 封新信")

            # 守护进程 --once：mock inbox -> sync -> publish -> manifest
            daemon_dir = tmp_path / "daemon-data"
            daemon_dir.mkdir()
            app2 = create_app(str(daemon_dir))
            seed2 = app2.config.get("SEED_INFO")
            if not seed2:
                raise AssertionError("daemon 数据目录没有示例设备")
            device2 = seed2["device_id"]
            objects.clear()
            requests.clear()
            daemon_inbox_prefix = f"flash/love/devices/{device2}/inbox/"
            daemon_note_text = "\n\n".join(
                [
                    "守护进程测试笔记：Flash 把这条笔记放进 OSS inbox，"
                    "本机守护进程会调用 sync_device_inbox 把它渲染入队。",
                    "随后守护进程发布 outbox，默认只发布新信，manifest.loop 保持为空。",
                    "设备从 OSS 直读 manifest 时会按 seq 显示这条笔记，没有新信时保持当前画面。",
                    "这条笔记需要足够长，以便验证多页分页也会进入 manifest 的 inbox 数组。",
                    "所有页面的 URL 都是长期 HTTPS 预签名地址，设备不需要保存 AccessKey。",
                    "测试完成后再次运行守护进程，应看到 imported=0 且 manifest 的 seq 保持稳定。",
                    "如果这条笔记太长，设备会在每次短按侧键时依次显示下一页，"
                    "因为每一页都有同一条笔记内递增的 seq。",
                    "守护进程每轮也会打印 sync/publish 统计，"
                    "方便在本机日志里确认有没有新内容被渲染和发布。",
                ]
            )
            objects[daemon_inbox_prefix + "1797940001000-daemon.json"] = {
                "data": json.dumps(
                    {
                        "id": "daemon-note",
                        "device": device2,
                        "title": "守护进程笔记",
                        "from_label": "爸爸",
                        "text": daemon_note_text,
                        "kind": "note",
                        "created": 1797940001000,
                    },
                    ensure_ascii=False,
                ).encode("utf-8"),
                "last_modified": "2026-12-20T12:00:00.000Z",
            }
            daemon_env = _seed_subprocess_env()
            daemon_cmd = [
                sys.executable,
                str(SERVER_DIR / "love_local_daemon.py"),
                "--once",
                "--device",
                device2,
                "--data-dir",
                str(daemon_dir),
                "--prefix",
                "flash",
                "--expires-days",
                "3650",
            ]
            # 锁文件测试：父进程持锁时第二个实例必须退出
            lock_path = daemon_dir / "love_local_daemon.lock"
            lock_handle = open(lock_path, "a+", encoding="utf-8")
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                locked = subprocess.run(
                    daemon_cmd,
                    capture_output=True,
                    text=True,
                    env=daemon_env,
                    timeout=60,
                )
            finally:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
                lock_handle.close()
            if locked.returncode == 0 or "已有" not in locked.stderr:
                raise AssertionError(
                    f"daemon 单实例锁未生效：rc={locked.returncode} "
                    f"stderr={locked.stderr}"
                )

            daemon_run = subprocess.run(
                daemon_cmd,
                capture_output=True,
                text=True,
                env=daemon_env,
                timeout=120,
            )
            if daemon_run.returncode != 0:
                raise AssertionError(
                    f"love_local_daemon.py --once 失败：{daemon_run.stderr}\n{daemon_run.stdout}"
                )
            if not (
                "OSS inbox:" in daemon_run.stdout
                and "OSS outbox:" in daemon_run.stdout
                and "MANIFEST_URL=https://" in daemon_run.stdout
            ):
                raise AssertionError(f"daemon 输出异常：{daemon_run.stdout}")
            daemon_manifest_key = f"flash/love/devices/{device2}/outbox/manifest.json"
            if daemon_manifest_key not in objects:
                raise AssertionError("daemon 未上传 outbox manifest")
            daemon_manifest = json.loads(
                objects[daemon_manifest_key]["data"].decode("utf-8")
            )
            conn = sqlite3.connect(str(daemon_dir / "love.sqlite3"))
            conn.row_factory = sqlite3.Row
            daemon_inbox_rows = conn.execute(
                "SELECT id, title, page_no, page_count FROM messages "
                "WHERE device_id = ? AND loop = 0 ORDER BY created_at, rowid",
                (device2,),
            ).fetchall()
            conn.close()
            if daemon_manifest["loop"] != []:
                raise AssertionError(
                    "daemon 默认只发布新信，不应包含历史 loop 队列"
                )
            if len(daemon_manifest["inbox"]) != len(daemon_inbox_rows) or not daemon_inbox_rows:
                raise AssertionError("daemon manifest 未包含新同步的笔记页")
            if len(daemon_inbox_rows) < 2:
                raise AssertionError(
                    f"daemon 测试笔记应分页为多页：{len(daemon_inbox_rows)}"
                )
            for item, row in zip(daemon_manifest["inbox"], daemon_inbox_rows):
                if item["id"] != row["id"] or item["title"] != "守护进程笔记":
                    raise AssertionError("daemon manifest inbox 页字段异常")
                page_key = f"flash/love/devices/{device2}/outbox/pages/{item['id']}.bin"
                _verify_presign(item["url"], config, page_key)
                if page_key not in objects:
                    raise AssertionError(f"daemon 未上传 outbox page：{page_key}")
                validate_frame(objects[page_key]["data"])
            manifest_url_line = next(
                line
                for line in daemon_run.stdout.splitlines()
                if line.startswith("MANIFEST_URL=")
            )
            daemon_manifest_url = manifest_url_line.split("=", 1)[1]
            _verify_presign(daemon_manifest_url, config, daemon_manifest_key)
            seq_before2 = {
                item["id"]: item["seq"] for item in daemon_manifest["inbox"]
            }
            keys_before2 = set(objects)
            daemon_run2 = subprocess.run(
                daemon_cmd,
                capture_output=True,
                text=True,
                env=daemon_env,
                timeout=120,
            )
            if daemon_run2.returncode != 0:
                raise AssertionError(
                    f"love_local_daemon.py 第二次 --once 失败：{daemon_run2.stderr}"
                )
            if "imported=0" not in daemon_run2.stdout:
                raise AssertionError(f"daemon 重跑未去重：{daemon_run2.stdout}")
            daemon_manifest2 = json.loads(
                objects[daemon_manifest_key]["data"].decode("utf-8")
            )
            if {item["id"]: item["seq"] for item in daemon_manifest2["inbox"]} != seq_before2:
                raise AssertionError("daemon 重跑后 manifest seq 变化")
            if set(objects) != keys_before2:
                raise AssertionError("daemon 重跑产生了多余对象")

            # OSS 未配置时 daemon --once 明确报错但不崩溃
            no_oss_env = {
                key: value
                for key, value in _seed_subprocess_env().items()
                if not key.startswith(("LOVE_OSS_", "FLASH_OSS_"))
            }
            no_oss_env["LOVE_OSS_ENV_FILE"] = str(tmp_path / "missing.env")
            no_oss = subprocess.run(
                [
                    sys.executable,
                    str(SERVER_DIR / "love_local_daemon.py"),
                    "--once",
                    "--device",
                    device2,
                    "--data-dir",
                    str(daemon_dir),
                ],
                capture_output=True,
                text=True,
                env=no_oss_env,
                timeout=60,
            )
            if no_oss.returncode == 0 or "OSS 未配置" not in no_oss.stderr:
                raise AssertionError(
                    f"daemon OSS 未配置时行为异常：rc={no_oss.returncode} "
                    f"stderr={no_oss.stderr}"
                )
            if "Traceback" in no_oss.stderr:
                raise AssertionError("daemon OSS 未配置时出现未捕获异常")

            notes.append(
                "OSS 直读：预签名 HTTPS URL 签名/有效期、publish outbox pages+manifest、"
                "默认 manifest.loop 为空且不发布历史循环信、inbox seq 单调、"
                "重复发布幂等、缺失点阵重渲染、最近 10 封新信环形队列（12 封只留最近 10 封、"
                "多页信整封完整保留、新信挤掉最旧一封、裁剪后 seq 仍单调、--max-letters 可配置）、"
                "love_local_daemon --once（仅新信）"
                "（sync→publish、单实例锁、未配置不崩溃）全部通过"
            )
        finally:
            server.shutdown()
            server.server_close()
    return notes


def check_admin_queue() -> list[str]:
    notes: list[str] = []
    # 清掉前面测试可能残留的 OSS 环境变量，确保本测试只使用自己的临时 env 文件。
    for key in list(os.environ):
        if key.startswith(("LOVE_OSS_", "FLASH_OSS_")):
            os.environ.pop(key, None)
    test_ak = "admin-ak"
    test_sk = "admin-sk"
    test_bucket = "love-admin-bucket"
    silent_logger = logging.getLogger("love.selftest.admin")
    silent_logger.disabled = True
    silent_logger.propagate = False

    with tempfile.TemporaryDirectory(prefix="love-admin-") as tmp:
        tmp_path = Path(tmp)
        objects: dict[str, dict] = {}
        requests: list[dict] = []
        handler = _make_mock_oss_handler(test_ak, test_sk, test_bucket, objects, requests)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = server.server_port
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            env_file = tmp_path / "oss.env"
            env_file.write_text(
                f"LOVE_OSS_ACCESS_KEY_ID={test_ak}\n"
                f"LOVE_OSS_ACCESS_KEY_SECRET={test_sk}\n"
                f"LOVE_OSS_BUCKET={test_bucket}\n"
                f"LOVE_OSS_ENDPOINT=http://127.0.0.1:{port}\n"
                "LOVE_OSS_PREFIX=flash\n",
                encoding="utf-8",
            )
            data_dir = tmp_path / "admin-data"
            app = create_app(data_dir, oss_env_file=str(env_file))
            seed = app.config.get("SEED_INFO")
            if not seed:
                raise AssertionError("管理 API 测试数据目录没有示例设备")
            device_id = seed["device_id"]
            invite = seed["invite_token"]
            client = app.test_client()
            config = load_oss_config(env_file=str(env_file))
            if not config.get("configured"):
                raise AssertionError(f"管理 API 测试 OSS 配置未生效：{config.get('missing')}")

            # 1) 空队列 GET：结构、无 CORS
            resp = client.get(f"/api/v1/admin/devices/{device_id}/queue")
            if resp.status_code != 200:
                raise AssertionError(f"空队列 GET 失败：{resp.status_code} {resp.get_data(as_text=True)}")
            empty = resp.get_json()
            if (
                empty.get("device_id") != device_id
                or empty.get("max_letters") != 10
                or not isinstance(empty.get("generated_at"), str)
                or empty.get("queue") != []
            ):
                raise AssertionError(f"空队列响应结构异常：{empty}")
            if "Access-Control-Allow-Origin" in resp.headers:
                raise AssertionError("本地管理 API 不应返回 CORS 头")

            # 2) 连续投 12 封新信：持久环形队列只保留最近 10 封，顺序与 seq 正确
            created: list[dict] = []
            for index in range(12):
                resp = client.post(
                    f"/api/v1/invites/{invite}/messages",
                    json={
                        "text": f"队列第 {index} 封信的正文，记得好好吃饭。",
                        "title": f"队列信 {index}",
                        "from_label": "爸爸",
                        "kind": "note",
                    },
                )
                if resp.status_code != 201:
                    raise AssertionError(f"管理 API 测试投信失败：{resp.get_json()}")
                body = resp.get_json()
                if not body.get("letter_id"):
                    raise AssertionError(f"投信响应缺少 letter_id：{body}")
                created.append(body)

            resp = client.get(f"/api/v1/admin/devices/{device_id}/queue")
            queue_body = resp.get_json()
            queue = queue_body["queue"]
            if len(queue) != 10:
                raise AssertionError(f"12 封新信后队列应只保留 10 封：{len(queue)}")
            expected_titles = [f"队列信 {index}" for index in range(2, 12)]
            if [item["title"] for item in queue] != expected_titles:
                raise AssertionError(
                    f"队列顺序/持久裁剪异常：{[item['title'] for item in queue]}"
                )
            for offset, item in enumerate(queue):
                source = created[offset + 2]
                if item["letter_id"] != source["letter_id"]:
                    raise AssertionError(f"letter_id 不稳定：{item} vs {source}")
                if item["seqs"] != [offset + 3] or item["page_count"] != 1:
                    raise AssertionError(f"队列成员 seq/page_count 异常：{item}")
                if (
                    item["from_label"] != "爸爸"
                    or item["text"] != f"队列第 {offset + 2} 封信的正文，记得好好吃饭。"
                    or not item.get("created_at")
                ):
                    raise AssertionError(f"队列成员字段异常：{item}")
            if [
                child
                for title in ("队列信 0", "队列信 1")
                if title in expected_titles
            ]:
                raise AssertionError("被挤出队列的旧信不应出现在 queue")

            manifest_key = f"flash/love/devices/{device_id}/outbox/manifest.json"
            published = publish_device(
                data_dir, device_id, config=config, logger=silent_logger
            )
            manifest = json.loads(objects[manifest_key]["data"].decode("utf-8"))
            if [item["title"] for item in manifest["inbox"]] != expected_titles:
                raise AssertionError(
                    f"发布 manifest.inbox 与队列不一致：{[i['title'] for i in manifest['inbox']]}"
                )
            if manifest["loop"] != []:
                raise AssertionError("管理队列发布后 manifest.loop 仍应为空")
            if [item["seq"] for item in manifest["inbox"]] != list(range(3, 13)):
                raise AssertionError(
                    f"manifest.inbox seq 异常：{[item['seq'] for item in manifest['inbox']]}"
                )
            for item in manifest["inbox"]:
                page_key = f"flash/love/devices/{device_id}/outbox/pages/{item['id']}.bin"
                _verify_presign(item["url"], config, page_key)
                if page_key not in objects:
                    raise AssertionError(f"manifest 引用页面未上传：{page_key}")
                validate_frame(objects[page_key]["data"])
            if published["inbox_kept_notes"] != 10:
                raise AssertionError(f"publish 队列统计异常：{published}")

            def manifest_items() -> list[dict]:
                return json.loads(
                    objects[manifest_key]["data"].decode("utf-8")
                )["inbox"]

            # 3) PATCH 校验错误：未知设备/信 404，空/超 150 字 400 且提示清晰
            target = queue[3]
            target_id = target["letter_id"]
            resp = client.patch(
                f"/api/v1/admin/devices/{device_id}/queue/let_missing",
                json={"text": "你好"},
            )
            if resp.status_code != 404 or not resp.get_json().get("error"):
                raise AssertionError(f"未知 letter_id 应 404：{resp.status_code} {resp.get_json()}")
            resp = client.patch(
                f"/api/v1/admin/devices/no_such_device/queue/{target_id}",
                json={"text": "你好"},
            )
            if resp.status_code != 404 or not resp.get_json().get("error"):
                raise AssertionError(f"未知设备应 404：{resp.status_code} {resp.get_json()}")
            for bad_payload in ({}, {"text": ""}, {"text": "   \n\t "}):
                resp = client.patch(
                    f"/api/v1/admin/devices/{device_id}/queue/{target_id}",
                    json=bad_payload,
                )
                if resp.status_code != 400 or not resp.get_json().get("error"):
                    raise AssertionError(
                        f"空正文/空字段应 400：{bad_payload} -> {resp.status_code} {resp.get_json()}"
                    )
                if "text" in bad_payload and resp.get_json().get("error") != (
                    "一页最多 150 字，请精简后再保存"
                ):
                    raise AssertionError(f"空正文错误提示异常：{resp.get_json()}")
            resp = client.patch(
                f"/api/v1/admin/devices/{device_id}/queue/{target_id}",
                json={"text": "爱" * (ONE_PAGE_MAX_CHARS + 1)},
            )
            if resp.status_code != 400 or resp.get_json().get("error") != (
                "一页最多 150 字，请精简后再保存"
            ):
                raise AssertionError(f"超 150 字校验异常：{resp.status_code} {resp.get_json()}")
            resp = client.patch(
                f"/api/v1/admin/devices/{device_id}/queue/{target_id}",
                json={"title": "标" * (MAX_TITLE_CHARS + 1)},
            )
            if resp.status_code != 400 or "标题最多" not in resp.get_json().get("error", ""):
                raise AssertionError(f"超长标题校验异常：{resp.status_code} {resp.get_json()}")
            resp = client.patch(
                f"/api/v1/admin/devices/{device_id}/queue/{target_id}",
                json={"from_label": "落" * 13},
            )
            if resp.status_code != 400 or "落款最多" not in resp.get_json().get("error", ""):
                raise AssertionError(f"超长落款校验异常：{resp.status_code} {resp.get_json()}")
            resp = client.patch(
                f"/api/v1/admin/devices/{device_id}/queue/{target_id}",
                json={"from_label": "   "},
            )
            if resp.status_code != 400 or not resp.get_json().get("error"):
                raise AssertionError(f"空落款校验异常：{resp.status_code} {resp.get_json()}")
            unchanged = client.get(f"/api/v1/admin/devices/{device_id}/queue").get_json()["queue"]
            if unchanged != queue:
                raise AssertionError("校验失败不应修改队列内容")

            # 4) PATCH 成功：修改标题/落款/正文 ≤150 字，保持位置/seq，单页 172800 点阵
            target_manifest_item = next(
                item for item in manifest_items() if item["seq"] == target["seqs"][0]
            )
            old_page_id = target_manifest_item["id"]
            old_bin_path = data_dir / "images" / f"{old_page_id}.bin"
            old_frame = old_bin_path.read_bytes()
            edited_text = ("编辑后的单页正文，记得好好吃饭，早点睡觉。" * 8)[:150]
            resp = client.patch(
                f"/api/v1/admin/devices/{device_id}/queue/{target_id}",
                json={
                    "title": "编辑后的标题",
                    "from_label": "妈妈",
                    "text": edited_text,
                },
            )
            if resp.status_code != 200:
                raise AssertionError(f"PATCH 编辑失败：{resp.status_code} {resp.get_data(as_text=True)}")
            edited = resp.get_json()
            if edited.get("ok") is not True:
                raise AssertionError(f"PATCH 响应缺少 ok=true：{edited}")
            letter = edited["letter"]
            if (
                letter["letter_id"] != target_id
                or letter["title"] != "编辑后的标题"
                or letter["from_label"] != "妈妈"
                or letter["text"] != edited_text.strip()
                or letter["seqs"] != target["seqs"]
                or letter["page_count"] != 1
            ):
                raise AssertionError(f"编辑后的 letter 字段异常：{letter}")
            if [item["letter_id"] for item in edited["queue"]] != [
                item["letter_id"] for item in queue
            ]:
                raise AssertionError("编辑后队列位置/顺序被打乱")
            if edited["queue"][3] != letter:
                raise AssertionError("PATCH 返回的 queue 未同步更新该信")
            queue_after_edit = client.get(
                f"/api/v1/admin/devices/{device_id}/queue"
            ).get_json()["queue"]
            if queue_after_edit != edited["queue"]:
                raise AssertionError("GET queue 与 PATCH 返回队列不一致")

            conn = sqlite3.connect(str(data_dir / "love.sqlite3"))
            conn.row_factory = sqlite3.Row
            target_rows = conn.execute(
                "SELECT * FROM messages WHERE device_id = ? AND letter_id = ?",
                (device_id, target_id),
            ).fetchall()
            if len(target_rows) != 1:
                raise AssertionError(f"编辑后消息页数异常：{len(target_rows)}")
            row = target_rows[0]
            if (
                row["id"] != old_page_id
                or row["title"] != "编辑后的标题"
                or row["from_label"] != "妈妈"
                or row["text"] != edited_text.strip()
                or row["page_count"] != 1
            ):
                raise AssertionError(f"编辑后的 DB 行异常：{dict(row)}")
            seq_row = conn.execute(
                "SELECT seq FROM outbox_seq WHERE device_id = ? AND message_id = ? AND page_no = 1",
                (device_id, old_page_id),
            ).fetchone()
            if seq_row is None or seq_row["seq"] != target["seqs"][0]:
                raise AssertionError(f"编辑后 seq 未保持原值：{seq_row}")
            conn.close()

            new_frame = old_bin_path.read_bytes()
            if len(new_frame) != FRAME_BYTES or len(new_frame) == len(old_frame) and new_frame == old_frame:
                raise AssertionError("编辑后未重新渲染或点阵大小异常")
            validate_frame(new_frame)
            edited_item = next(
                item for item in manifest_items() if item["seq"] == target["seqs"][0]
            )
            edited_page_key = f"flash/love/devices/{device_id}/outbox/pages/{old_page_id}.bin"
            if (
                edited_item["id"] != old_page_id
                or edited_item["title"] != "编辑后的标题"
                or edited_item["from_label"] != "妈妈"
                or edited_item["page_count"] != 1
            ):
                raise AssertionError(f"编辑后 manifest 页面元数据异常：{edited_item}")
            _verify_presign(edited_item["url"], config, edited_page_key)
            if objects[edited_page_key]["data"] != new_frame:
                raise AssertionError("编辑后 OSS outbox 页面未更新为新点阵")
            validate_frame(objects[edited_page_key]["data"])
            if [item["title"] for item in manifest_items()] != [
                item["title"] for item in queue_after_edit
            ]:
                raise AssertionError("编辑后 manifest 与队列顺序不一致")

            # 部分字段 PATCH：只改 title，保持 from_label/text/seq/顺序
            resp = client.patch(
                f"/api/v1/admin/devices/{device_id}/queue/{target_id}",
                json={"title": "只改标题"},
            )
            if resp.status_code != 200:
                raise AssertionError(f"部分字段 PATCH 失败：{resp.status_code} {resp.get_json()}")
            partial_letter = resp.get_json()["letter"]
            if (
                partial_letter["title"] != "只改标题"
                or partial_letter["from_label"] != "妈妈"
                or partial_letter["text"] != edited_text.strip()
                or partial_letter["seqs"] != target["seqs"]
            ):
                raise AssertionError(f"部分字段编辑异常：{partial_letter}")
            partial_item = next(
                item for item in manifest_items() if item["seq"] == target["seqs"][0]
            )
            if partial_item["title"] != "只改标题":
                raise AssertionError("只改标题后 manifest 未更新")
            partial_frame = old_bin_path.read_bytes()
            if objects[edited_page_key]["data"] != partial_frame:
                raise AssertionError("只改标题后 OSS outbox 点阵未更新")

            # 重复 publish + daemon 一轮：不撤掉编辑结果
            keys_before_edit = set(objects)
            seq_before_edit = {item["id"]: item["seq"] for item in manifest_items()}
            publish_device(data_dir, device_id, config=config, logger=silent_logger)
            from love_local_daemon import run_once

            repeat_run = run_once(
                data_dir, device_id, config=config, logger=silent_logger
            )
            if not repeat_run.get("ok"):
                raise AssertionError(f"编辑后 daemon run_once 失败：{repeat_run}")
            repeat_manifest = manifest_items()
            if {item["id"]: item["seq"] for item in repeat_manifest} != seq_before_edit:
                raise AssertionError("重复 publish/daemon 后编辑结果 seq 变化")
            if set(objects) != keys_before_edit:
                raise AssertionError("编辑后重复 publish 产生了多余对象")
            still_edited = next(
                item for item in repeat_manifest if item["id"] == old_page_id
            )
            if (
                still_edited["title"] != "只改标题"
                or still_edited["from_label"] != "妈妈"
                or objects[edited_page_key]["data"] != partial_frame
            ):
                raise AssertionError("重复 publish/daemon 撤掉了编辑结果")

            # 5) 多页长信 -> 编辑为 ≤150 字单页：删掉多余页，保留第一页 seq/位置
            long_title = "管理多页信"
            long_text = "\n\n".join(
                ["这是一封会被编辑成单页的多页长信，用于验证多页合并后删掉多余页并保留队列位置与 seq。"] * 8
            )
            long_inbox_key = (
                f"flash/love/devices/{device_id}/inbox/1797950000000-adminlong.json"
            )
            objects[long_inbox_key] = {
                "data": json.dumps(
                    {
                        "id": "admin-long",
                        "device": device_id,
                        "title": long_title,
                        "from_label": "爸爸",
                        "text": long_text,
                        "kind": "note",
                        "created": 1797950000000,
                    },
                    ensure_ascii=False,
                ).encode("utf-8"),
                "last_modified": "2026-12-20T15:00:00.000Z",
            }
            long_sync = sync_device_inbox(
                data_dir, device_id, config=config, logger=silent_logger
            )
            if long_sync["imported"] != 1 or not long_sync["items"]:
                raise AssertionError(f"管理 API 测试多页长信同步失败：{long_sync}")
            long_message_ids = long_sync["items"][0]["message_ids"]
            if len(long_message_ids) < 2:
                raise AssertionError(f"管理多页长信应至少 2 页：{len(long_message_ids)}")
            queue_with_long = client.get(
                f"/api/v1/admin/devices/{device_id}/queue"
            ).get_json()["queue"]
            long_entry = next(
                item for item in queue_with_long if item["title"] == long_title
            )
            if long_entry["page_count"] != len(long_message_ids) or len(long_entry["seqs"]) != len(long_message_ids):
                raise AssertionError(f"多页信入队分组异常：{long_entry}")
            long_letter_id = long_entry["letter_id"]
            long_before_ids = [item["letter_id"] for item in queue_with_long]

            publish_device(data_dir, device_id, config=config, logger=silent_logger)
            long_manifest_items = [
                item for item in manifest_items() if item["title"] == long_title
            ]
            if [item["id"] for item in long_manifest_items] != long_message_ids:
                raise AssertionError("多页信发布页面不完整")
            for item in long_manifest_items:
                page_key = f"flash/love/devices/{device_id}/outbox/pages/{item['id']}.bin"
                if page_key not in objects:
                    raise AssertionError(f"多页信页面未上传：{page_key}")
                validate_frame(objects[page_key]["data"])
            max_seq_before_merge = max(
                item["seq"] for item in manifest_items()
            )
            first_long_seq = long_entry["seqs"][0]
            first_long_id = long_message_ids[0]
            resp = client.patch(
                f"/api/v1/admin/devices/{device_id}/queue/{long_letter_id}",
                json={"text": "多页改成一页后的短正文"},
            )
            if resp.status_code != 200:
                raise AssertionError(f"多页信编辑失败：{resp.status_code} {resp.get_data(as_text=True)}")
            merged = resp.get_json()
            merged_letter = merged["letter"]
            if (
                merged_letter["page_count"] != 1
                or merged_letter["seqs"] != [first_long_seq]
                or merged_letter["text"] != "多页改成一页后的短正文"
            ):
                raise AssertionError(f"多页合并后 letter 异常：{merged_letter}")
            if [item["letter_id"] for item in merged["queue"]] != long_before_ids:
                raise AssertionError("多页信编辑后队列顺序变化")
            merged_manifest = manifest_items()
            if any(item["id"] in long_message_ids[1:] for item in merged_manifest):
                raise AssertionError("多页合并后 manifest 仍包含多余页")
            merged_item = next(
                item for item in merged_manifest if item["id"] == first_long_id
            )
            if (
                merged_item["page_count"] != 1
                or merged_item["page_no"] != 1
                or merged_item["seq"] != first_long_seq
            ):
                raise AssertionError(f"多页合并后保留页异常：{merged_item}")
            for extra_id in long_message_ids[1:]:
                if (data_dir / "images" / f"{extra_id}.bin").exists():
                    raise AssertionError(f"多页合并后多余本地页面未删除：{extra_id}")
                extra_key = f"flash/love/devices/{device_id}/outbox/pages/{extra_id}.bin"
                if extra_key in objects:
                    raise AssertionError(f"多页合并后多余 outbox 页面未清理：{extra_key}")
            conn = sqlite3.connect(str(data_dir / "love.sqlite3"))
            conn.row_factory = sqlite3.Row
            merged_rows = conn.execute(
                "SELECT id FROM messages WHERE device_id = ? AND letter_id = ?",
                (device_id, long_letter_id),
            ).fetchall()
            orphan_seq = conn.execute(
                "SELECT 1 FROM outbox_seq WHERE device_id = ? AND message_id = ?",
                (device_id, long_message_ids[-1]),
            ).fetchone()
            conn.close()
            if [row["id"] for row in merged_rows] != [first_long_id]:
                raise AssertionError("多页合并后 DB 页行未删除多余页")
            if orphan_seq is None:
                raise AssertionError("删除多余页后应保留 outbox_seq 高水位记录")

            # 合并后新信 seq 仍大于设备见过的最大 seq（不复用）
            resp = client.post(
                f"/api/v1/invites/{invite}/messages",
                json={
                    "text": "多页合并后到达的新信",
                    "title": "合并后新信",
                    "from_label": "妈妈",
                    "kind": "note",
                },
            )
            if resp.status_code != 201:
                raise AssertionError(f"合并后新信投递失败：{resp.get_json()}")
            queue_after_new = client.get(
                f"/api/v1/admin/devices/{device_id}/queue"
            ).get_json()["queue"]
            if len(queue_after_new) != 10 or queue_after_new[-1]["title"] != "合并后新信":
                raise AssertionError(f"合并后新信未进队/挤出异常：{[i['title'] for i in queue_after_new]}")
            if min(queue_after_new[-1]["seqs"]) <= max_seq_before_merge:
                raise AssertionError(
                    f"合并多余页后新信 seq 复用或回退：{queue_after_new[-1]['seqs']} <= {max_seq_before_merge}"
                )
            publish_device(data_dir, device_id, config=config, logger=silent_logger)
            if [item["title"] for item in manifest_items()] != [
                item["title"] for item in queue_after_new
            ]:
                raise AssertionError("合并后新信发布 manifest 与队列不一致")

            # 6) DELETE：从 manifest/队列移除，不补位、不复活，保持顺序
            delete_queue = client.get(
                f"/api/v1/admin/devices/{device_id}/queue"
            ).get_json()["queue"]
            delete_target = next(
                item for item in delete_queue if item["title"] == long_title
            )
            delete_letter_id = delete_target["letter_id"]
            delete_seq = delete_target["seqs"][0]
            if delete_seq != first_long_seq:
                raise AssertionError(f"多页合并后被删除信 seq 异常：{delete_target}")
            resp = client.delete(
                f"/api/v1/admin/devices/{device_id}/queue/{delete_letter_id}"
            )
            if resp.status_code != 200:
                raise AssertionError(f"DELETE 队列成员失败：{resp.status_code} {resp.get_data(as_text=True)}")
            deleted_body = resp.get_json()
            deleted_queue = deleted_body["queue"]
            if (
                deleted_body.get("ok") is not True
                or len(deleted_queue) != 9
                or [item["letter_id"] for item in deleted_queue]
                != [item["letter_id"] for item in delete_queue if item["letter_id"] != delete_letter_id]
            ):
                raise AssertionError(f"DELETE 后队列异常：{deleted_body}")
            deleted_titles = [item["title"] for item in deleted_queue]
            if long_title in deleted_titles:
                raise AssertionError("DELETE 后目标信仍在队列")
            if any(title in deleted_titles for title in ("队列信 0", "队列信 1", "队列信 2")):
                raise AssertionError(f"DELETE 后被挤出旧信复活补位：{deleted_titles}")
            deleted_page_key = (
                f"flash/love/devices/{device_id}/outbox/pages/{first_long_id}.bin"
            )
            if deleted_page_key in objects:
                raise AssertionError("DELETE 后该信 outbox 页面对象未清理")
            if deleted_page_key in [
                f"flash/love/devices/{device_id}/outbox/pages/{item['id']}.bin"
                for item in manifest_items()
            ]:
                raise AssertionError("DELETE 后 manifest 仍引用该信页面")
            if [item["title"] for item in manifest_items()] != deleted_titles:
                raise AssertionError("DELETE 后 manifest 与队列不一致")

            conn = sqlite3.connect(str(data_dir / "love.sqlite3"))
            conn.row_factory = sqlite3.Row
            gone_rows = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE device_id = ? AND letter_id = ?",
                (device_id, delete_letter_id),
            ).fetchone()[0]
            tombstone = conn.execute(
                "SELECT state, text FROM inbox_queue WHERE device_id = ? AND letter_id = ?",
                (device_id, delete_letter_id),
            ).fetchone()
            import_marker = conn.execute(
                "SELECT 1 FROM oss_imports WHERE oss_key = ?", (long_inbox_key,)
            ).fetchone()
            seq_high_water = conn.execute(
                "SELECT 1 FROM outbox_seq WHERE device_id = ? AND message_id = ?",
                (device_id, first_long_id),
            ).fetchone()
            conn.close()
            if gone_rows != 0:
                raise AssertionError("DELETE 后 messages 仍保留该信页面")
            if tombstone is None or tombstone["state"] != "deleted" or tombstone["text"] != "":
                raise AssertionError(f"DELETE 后队列墓碑异常：{tombstone and dict(tombstone)}")
            if import_marker is None:
                raise AssertionError("DELETE 不应删除 oss_imports 记录（否则 OSS sync 会复活该信）")
            if seq_high_water is None:
                raise AssertionError("DELETE 不应回收 outbox_seq 高水位记录")
            resp = client.delete(
                f"/api/v1/admin/devices/{device_id}/queue/{delete_letter_id}"
            )
            if resp.status_code != 404:
                raise AssertionError(f"重复 DELETE 应 404：{resp.status_code}")

            # 重复 publish / OSS sync / daemon：不复活已删除或被挤出的信
            publish_device(data_dir, device_id, config=config, logger=silent_logger)
            reappeared_sync = sync_device_inbox(
                data_dir, device_id, config=config, logger=silent_logger
            )
            if reappeared_sync["imported"] != 0:
                raise AssertionError(f"重复 OSS sync 不应重新导入已删除信：{reappeared_sync}")
            if not run_once(data_dir, device_id, config=config, logger=silent_logger).get("ok"):
                raise AssertionError("删除后 daemon run_once 失败")
            after_delete_publish = manifest_items()
            if [item["title"] for item in after_delete_publish] != deleted_titles:
                raise AssertionError(
                    f"重复 publish/sync 复活了旧信：{[i['title'] for i in after_delete_publish]}"
                )
            if len(client.get(f"/api/v1/admin/devices/{device_id}/queue").get_json()["queue"]) != 9:
                raise AssertionError("重复 publish 后队列长度变化")

            # 7) 删除后新信先填满 10 封，再多来一封挤掉当前最旧（不复活历史）
            resp = client.post(
                f"/api/v1/invites/{invite}/messages",
                json={
                    "text": "删除后补位的新信",
                    "title": "删除后补位",
                    "from_label": "妈妈",
                    "kind": "note",
                },
            )
            if resp.status_code != 201:
                raise AssertionError(f"删除后新信投递失败：{resp.get_json()}")
            q_fill = client.get(f"/api/v1/admin/devices/{device_id}/queue").get_json()["queue"]
            if len(q_fill) != 10 or q_fill[-1]["title"] != "删除后补位":
                raise AssertionError(f"删除后新信未填满到 10 封：{[i['title'] for i in q_fill]}")
            publish_device(data_dir, device_id, config=config, logger=silent_logger)
            if [item["title"] for item in manifest_items()] != [item["title"] for item in q_fill]:
                raise AssertionError("删除后补位新信未正确发布")

            resp = client.post(
                f"/api/v1/invites/{invite}/messages",
                json={
                    "text": "填满后再来一封新信",
                    "title": "填满后再来",
                    "from_label": "妈妈",
                    "kind": "note",
                },
            )
            if resp.status_code != 201:
                raise AssertionError(f"第二次新信投递失败：{resp.get_json()}")
            q_trim = client.get(f"/api/v1/admin/devices/{device_id}/queue").get_json()["queue"]
            if len(q_trim) != 10 or q_trim[-1]["title"] != "填满后再来":
                raise AssertionError(f"新信挤掉最旧失败：{[i['title'] for i in q_trim]}")
            if q_trim[0]["title"] != q_fill[1]["title"]:
                raise AssertionError("新信未按顺序挤掉当前最旧 member")
            if any(title in [i["title"] for i in q_trim] for title in ("队列信 0", "队列信 1")):
                raise AssertionError("新信挤旧后历史被挤出信复活")
            publish_device(data_dir, device_id, config=config, logger=silent_logger)
            if [item["title"] for item in manifest_items()] != [item["title"] for item in q_trim]:
                raise AssertionError("新信挤旧后 manifest 与队列不一致")

            # 8) 与 daemon/publish 并发：锁保证编辑/删除不会旧 manifest 覆盖
            import concurrent.futures

            concurrent_queue = client.get(
                f"/api/v1/admin/devices/{device_id}/queue"
            ).get_json()["queue"]
            concurrent_target = concurrent_queue[2]
            concurrent_delete = concurrent_queue[4]
            errors: list[BaseException] = []

            def _publisher_loop() -> None:
                try:
                    for _ in range(3):
                        publish_device(
                            data_dir, device_id, config=config, logger=silent_logger
                        )
                except BaseException as exc:  # pragma: no cover - 测试收集
                    errors.append(exc)

            def _daemon_loop() -> None:
                try:
                    for _ in range(3):
                        outcome = run_once(
                            data_dir, device_id, config=config, logger=silent_logger
                        )
                        if not outcome.get("ok"):
                            errors.append(AssertionError(f"并发 daemon 失败：{outcome}"))
                except BaseException as exc:  # pragma: no cover - 测试收集
                    errors.append(exc)

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(_publisher_loop)
                f2 = pool.submit(_daemon_loop)
                resp = client.patch(
                    f"/api/v1/admin/devices/{device_id}/queue/{concurrent_target['letter_id']}",
                    json={
                        "title": "并发编辑标题",
                        "from_label": "并发落款",
                        "text": "并发编辑后的正文，保持顺序。",
                    },
                )
                if resp.status_code != 200:
                    raise AssertionError(f"并发期间 PATCH 失败：{resp.status_code} {resp.get_json()}")
                resp = client.delete(
                    f"/api/v1/admin/devices/{device_id}/queue/{concurrent_delete['letter_id']}"
                )
                if resp.status_code != 200:
                    raise AssertionError(f"并发期间 DELETE 失败：{resp.status_code} {resp.get_json()}")
                f1.result(timeout=60)
                f2.result(timeout=60)
            if errors:
                raise AssertionError(f"并发 publish/daemon 出错：{errors}")
            publish_device(data_dir, device_id, config=config, logger=silent_logger)
            final_queue = client.get(
                f"/api/v1/admin/devices/{device_id}/queue"
            ).get_json()["queue"]
            final_manifest = manifest_items()
            if [item["title"] for item in final_manifest] != [
                item["title"] for item in final_queue
            ]:
                raise AssertionError(
                    f"并发后 manifest 未保持编辑/删除结果："
                    f"{[i['title'] for i in final_manifest]} vs {[i['title'] for i in final_queue]}"
                )
            if any(item["letter_id"] == concurrent_delete["letter_id"] for item in final_queue):
                raise AssertionError("并发后已删除信仍在队列")
            edited_final = next(
                item for item in final_queue
                if item["letter_id"] == concurrent_target["letter_id"]
            )
            if (
                edited_final["title"] != "并发编辑标题"
                or edited_final["from_label"] != "并发落款"
                or edited_final["text"] != "并发编辑后的正文，保持顺序。"
            ):
                raise AssertionError(f"并发后编辑结果丢失：{edited_final}")
            manifest_by_id = {item["id"]: item for item in final_manifest}
            if len(final_manifest) != len(final_queue):
                raise AssertionError("并发后 manifest 页数与单页队列不一致")
            for item in final_manifest:
                page_key = f"flash/love/devices/{device_id}/outbox/pages/{item['id']}.bin"
                _verify_presign(item["url"], config, page_key)
                validate_frame(objects[page_key]["data"])
                if manifest_by_id[item["id"]]["seq"] != item["seq"]:
                    raise AssertionError("并发后 manifest seq 异常")

            # 9) OSS 未配置：GET 正常，PATCH/DELETE 清晰 503，不修改状态、不崩溃
            unconfigured_dir = tmp_path / "unconfigured-data"
            app_unconfigured = create_app(
                unconfigured_dir, oss_env_file=str(tmp_path / "missing.env")
            )
            seed_unconfigured = app_unconfigured.config.get("SEED_INFO")
            client_unconfigured = app_unconfigured.test_client()
            unconf_device = seed_unconfigured["device_id"]
            unconf_invite = seed_unconfigured["invite_token"]
            resp = client_unconfigured.post(
                f"/api/v1/invites/{unconf_invite}/messages",
                json={"text": "未配置 OSS 的信", "title": "未配置", "from_label": "爸爸", "kind": "note"},
            )
            if resp.status_code != 201:
                raise AssertionError("未配置 OSS 时投信不应失败")
            unconf_letter_id = resp.get_json()["letter_id"]
            resp = client_unconfigured.get(
                f"/api/v1/admin/devices/{unconf_device}/queue"
            )
            if resp.status_code != 200 or len(resp.get_json()["queue"]) != 1:
                raise AssertionError(f"未配置 OSS 时 GET queue 应正常：{resp.status_code} {resp.get_json()}")
            resp = client_unconfigured.patch(
                f"/api/v1/admin/devices/{unconf_device}/queue/{unconf_letter_id}",
                json={"text": "未配置 OSS 时编辑"},
            )
            if (
                resp.status_code != 503
                or "OSS 未配置" not in resp.get_json().get("error", "")
                or test_ak in resp.get_data(as_text=True)
                or test_sk in resp.get_data(as_text=True)
            ):
                raise AssertionError(f"未配置 OSS PATCH 响应异常：{resp.status_code} {resp.get_json()}")
            resp = client_unconfigured.delete(
                f"/api/v1/admin/devices/{unconf_device}/queue/{unconf_letter_id}"
            )
            if resp.status_code != 503 or "OSS 未配置" not in resp.get_json().get("error", ""):
                raise AssertionError(f"未配置 OSS DELETE 响应异常：{resp.status_code} {resp.get_json()}")
            still_there = client_unconfigured.get(
                f"/api/v1/admin/devices/{unconf_device}/queue"
            ).get_json()["queue"]
            if len(still_there) != 1 or still_there[0]["text"] != "未配置 OSS 的信":
                raise AssertionError("未配置 OSS 时编辑/删除不应修改持久状态")

            # 10) 已有 DB 迁移/回填：v0.2.4 旧库（无 letter_id / inbox_queue）
            legacy_dir = tmp_path / "legacy-data"
            legacy_dir.mkdir()
            legacy_db = legacy_dir / "love.sqlite3"
            legacy_device = "860000000000888"
            multi_title = "多页旧信"
            multi_text = "\n\n".join(
                ["这是一封旧的多页信，用来验证环形队列的分组和正文还原。"] * 8
            )
            multi_pages = render_pages(multi_text, "爸爸", multi_title)
            if len(multi_pages) != 2:
                raise AssertionError(f"迁移测试多页正文应排成 2 页：{len(multi_pages)}")
            legacy_conn = sqlite3.connect(str(legacy_db))
            legacy_conn.executescript(
                """
                CREATE TABLE devices (
                    id TEXT PRIMARY KEY, token TEXT NOT NULL,
                    name TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
                CREATE TABLE invites (
                    token TEXT PRIMARY KEY, device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                    label TEXT NOT NULL DEFAULT '宝贝', revoked INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL);
                CREATE TABLE messages (
                    id TEXT PRIMARY KEY, device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                    invite_token TEXT, from_label TEXT NOT NULL, text TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL,
                    shown_at TEXT, acked_at TEXT, kind TEXT NOT NULL DEFAULT 'message',
                    title TEXT NOT NULL DEFAULT '', page_no INTEGER NOT NULL DEFAULT 1,
                    page_count INTEGER NOT NULL DEFAULT 1, loop INTEGER NOT NULL DEFAULT 0,
                    batch_id TEXT NOT NULL DEFAULT '');
                CREATE INDEX idx_messages_device_status
                    ON messages(device_id, status, created_at);
                CREATE TABLE oss_imports (
                    oss_key TEXT PRIMARY KEY, device_id TEXT NOT NULL,
                    source_id TEXT NOT NULL DEFAULT '', message_ids TEXT NOT NULL DEFAULT '[]',
                    page_count INTEGER NOT NULL DEFAULT 0, imported_at TEXT NOT NULL);
                CREATE INDEX idx_oss_imports_device ON oss_imports(device_id);
                CREATE TABLE outbox_seq (
                    device_id TEXT NOT NULL, message_id TEXT NOT NULL, page_no INTEGER NOT NULL,
                    seq INTEGER NOT NULL, PRIMARY KEY (device_id, message_id, page_no));
                CREATE INDEX idx_outbox_seq_device_seq ON outbox_seq(device_id, seq);
                """
            )
            legacy_conn.execute(
                "INSERT INTO devices (id, token, name, created_at) VALUES (?, ?, ?, ?)",
                (legacy_device, "dev_legacy", "旧库工牌", "2026-01-01T00:00:00Z"),
            )
            legacy_conn.execute(
                "INSERT INTO invites (token, device_id, label, revoked, created_at) VALUES (?, ?, ?, 0, ?)",
                ("inv_legacy", legacy_device, "爸爸", "2026-01-01T00:00:00Z"),
            )
            for seq_value in range(1, 18):
                title = f"旧信 {seq_value}" if seq_value <= 7 else f"旧队列信 {seq_value}"
                msg_id = f"msg_legacy_{seq_value:02d}"
                legacy_conn.execute(
                    """
                    INSERT INTO messages
                        (id, device_id, from_label, text, status, created_at, kind,
                         title, page_no, page_count, loop, batch_id)
                    VALUES (?, ?, '爸爸', ?, 'pending', ?, 'note', ?, 1, 1, 0, ?)
                    """,
                    (
                        msg_id,
                        legacy_device,
                        f"历史消息正文 {seq_value}",
                        f"2026-01-01T00:00:{seq_value:02d}Z",
                        title,
                        f"bat_legacy_{seq_value:02d}",
                    ),
                )
                legacy_conn.execute(
                    "INSERT INTO outbox_seq (device_id, message_id, page_no, seq) VALUES (?, ?, 1, ?)",
                    (legacy_device, msg_id, seq_value),
                )
            legacy_conn.commit()
            legacy_conn.close()
            legacy_app = create_app(legacy_dir, seed=False)
            legacy_client = legacy_app.test_client()
            resp = legacy_client.get(
                f"/api/v1/admin/devices/{legacy_device}/queue"
            )
            if resp.status_code != 200:
                raise AssertionError(f"旧库迁移后 GET queue 失败：{resp.status_code} {resp.get_text()}")
            legacy_queue = resp.get_json()["queue"]
            if len(legacy_queue) != 10:
                raise AssertionError(f"旧库迁移后应列出最近 10 封：{len(legacy_queue)}")
            expected_legacy_titles = [f"旧队列信 {i}" for i in range(8, 18)]
            if [item["title"] for item in legacy_queue] != expected_legacy_titles:
                raise AssertionError(
                    f"旧库迁移队列顺序异常：{[i['title'] for i in legacy_queue]}"
                )
            for offset, seq_value in enumerate(range(8, 18)):
                item = legacy_queue[offset]
                if (
                    item["letter_id"] != f"bat_legacy_{seq_value:02d}"
                    or item["seqs"] != [seq_value]
                    or item["page_count"] != 1
                    or item["text"] != f"历史消息正文 {seq_value}"
                ):
                    raise AssertionError(f"旧库单页分组/回填异常：{item}")
            legacy_conn = sqlite3.connect(str(legacy_db))
            legacy_conn.row_factory = sqlite3.Row
            missing_letter_ids = legacy_conn.execute(
                "SELECT COUNT(*) FROM messages WHERE letter_id = '' OR letter_id IS NULL"
            ).fetchone()[0]
            state_counts = {
                row["state"]: row["count"]
                for row in legacy_conn.execute(
                    "SELECT state, COUNT(*) AS count FROM inbox_queue GROUP BY state"
                )
            }
            legacy_conn.close()
            if missing_letter_ids != 0:
                raise AssertionError("旧库迁移后仍有消息缺少 letter_id")
            if state_counts != {"active": 10, "evicted": 7}:
                raise AssertionError(f"旧库迁移环形队列状态异常：{state_counts}")
            # 重复 init_db 幂等，不改变队列成员/顺序/状态
            create_app(legacy_dir, seed=False)
            legacy_again = legacy_client.get(
                f"/api/v1/admin/devices/{legacy_device}/queue"
            ).get_json()["queue"]
            if [i["letter_id"] for i in legacy_again] != [
                i["letter_id"] for i in legacy_queue
            ] or [i["seqs"] for i in legacy_again] != [i["seqs"] for i in legacy_queue]:
                raise AssertionError("旧库重复迁移后队列顺序/seq 变化")
            # 旧库迁移后新信仍进入环形队列、旧 evicted 不复活
            resp = legacy_client.post(
                "/api/v1/invites/inv_legacy/messages",
                json={"text": "旧库迁移后的新信", "title": "迁移后新信", "from_label": "妈妈", "kind": "note"},
            )
            if resp.status_code != 201:
                raise AssertionError(f"旧库迁移后投信失败：{resp.get_json()}")
            legacy_new_queue = legacy_client.get(
                f"/api/v1/admin/devices/{legacy_device}/queue"
            ).get_json()["queue"]
            if len(legacy_new_queue) != 10 or legacy_new_queue[-1]["title"] != "迁移后新信":
                raise AssertionError("旧库迁移后新信未正确入队/挤出")
            if any(item["title"].startswith("旧信 ") for item in legacy_new_queue):
                raise AssertionError("旧库迁移后历史被挤出信复活")

            # 旧库多页信分组/回填（同 batch_id 多页合成一封）
            legacy_multi_dir = tmp_path / "legacy-multi-data"
            legacy_multi_dir.mkdir()
            legacy_multi_db = legacy_multi_dir / "love.sqlite3"
            multi_device = "860000000000889"
            legacy_multi_conn = sqlite3.connect(str(legacy_multi_db))
            legacy_multi_conn.executescript(
                """
                CREATE TABLE devices (
                    id TEXT PRIMARY KEY, token TEXT NOT NULL,
                    name TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
                CREATE TABLE messages (
                    id TEXT PRIMARY KEY, device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                    invite_token TEXT, from_label TEXT NOT NULL, text TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL,
                    shown_at TEXT, acked_at TEXT, kind TEXT NOT NULL DEFAULT 'message',
                    title TEXT NOT NULL DEFAULT '', page_no INTEGER NOT NULL DEFAULT 1,
                    page_count INTEGER NOT NULL DEFAULT 1, loop INTEGER NOT NULL DEFAULT 0,
                    batch_id TEXT NOT NULL DEFAULT '');
                CREATE TABLE outbox_seq (
                    device_id TEXT NOT NULL, message_id TEXT NOT NULL, page_no INTEGER NOT NULL,
                    seq INTEGER NOT NULL, PRIMARY KEY (device_id, message_id, page_no));
                """
            )
            legacy_multi_conn.execute(
                "INSERT INTO devices (id, token, name, created_at) VALUES (?, ?, ?, ?)",
                (multi_device, "dev_legacy_multi", "旧库多页", "2026-01-01T00:00:00Z"),
            )
            for page_no, page in enumerate(multi_pages, 1):
                legacy_multi_conn.execute(
                    """
                    INSERT INTO messages
                        (id, device_id, from_label, text, status, created_at, kind,
                         title, page_no, page_count, loop, batch_id)
                    VALUES (?, ?, '爸爸', ?, 'pending', ?, 'note', ?, ?, 2, 0, 'bat_legacy_multi')
                    """,
                    (
                        f"msg_legacy_multi_{page_no}",
                        multi_device,
                        page.text,
                        "2026-01-01T00:01:00Z",
                        multi_title,
                        page_no,
                    ),
                )
            legacy_multi_conn.execute(
                """
                INSERT INTO messages
                    (id, device_id, from_label, text, status, created_at, kind,
                     title, page_no, page_count, loop, batch_id)
                VALUES
                    ('msg_legacy_single', ?, '爸爸', '旧库单页正文', 'pending',
                     '2026-01-01T00:02:00Z', 'note', '旧库单页', 1, 1, 0, 'bat_legacy_single')
                """,
                (multi_device,),
            )
            for page_no in range(1, len(multi_pages) + 1):
                legacy_multi_conn.execute(
                    "INSERT INTO outbox_seq (device_id, message_id, page_no, seq) VALUES (?, ?, ?, ?)",
                    (multi_device, f"msg_legacy_multi_{page_no}", page_no, page_no),
                )
            legacy_multi_conn.execute(
                "INSERT INTO outbox_seq (device_id, message_id, page_no, seq) VALUES (?, ?, 1, ?)",
                (multi_device, "msg_legacy_single", len(multi_pages) + 1),
            )
            legacy_multi_conn.commit()
            legacy_multi_conn.close()
            legacy_multi_app = create_app(legacy_multi_dir, seed=False)
            legacy_multi_client = legacy_multi_app.test_client()
            legacy_multi_queue = legacy_multi_client.get(
                f"/api/v1/admin/devices/{multi_device}/queue"
            ).get_json()["queue"]
            if len(legacy_multi_queue) != 2:
                raise AssertionError(f"旧库多页迁移应分组为 2 封信：{legacy_multi_queue}")
            migrated_multi = legacy_multi_queue[0]
            if (
                migrated_multi["letter_id"] != "bat_legacy_multi"
                or migrated_multi["seqs"] != [1, 2]
                or migrated_multi["page_count"] != 2
                or migrated_multi["title"] != multi_title
                or "".join(migrated_multi["text"].split()) != "".join(multi_text.split())
            ):
                raise AssertionError(f"旧库多页分组/回填异常：{migrated_multi}")
            if (
                legacy_multi_queue[1]["letter_id"] != "bat_legacy_single"
                or legacy_multi_queue[1]["seqs"] != [3]
                or legacy_multi_queue[1]["page_count"] != 1
            ):
                raise AssertionError(f"旧库多页同库单页异常：{legacy_multi_queue[1]}")

            # CLI 启动参数：--env-file 与默认端口 5002 提示
            help_proc = subprocess.run(
                [sys.executable, str(SERVER_DIR / "app.py"), "--help"],
                capture_output=True,
                text=True,
                env=_seed_subprocess_env(),
                timeout=60,
            )
            if (
                help_proc.returncode != 0
                or "--env-file" not in help_proc.stdout
                or "5002" not in help_proc.stdout
            ):
                raise AssertionError(
                    f"app.py --help 缺少管理服务参数：{help_proc.stdout}\n{help_proc.stderr}"
                )
            notes.append(
                "本地管理 API（Flash Web 管理环形队列）：GET/PATCH/DELETE 全链路通过；"
                "旧库 letter_id 回填/分组/最近 10 封迁移通过；编辑保持顺序与 seq、"
                "单页 172800 点阵与 manifest/outbox 更新、多页合并删多余页、"
                ">150/空/未知 letter_id 报错、删除不复活旧信且 manifest/sync 幂等、"
                "删除后新信填满并挤掉最旧、与 daemon/publish 并发锁不丢编辑/删除、"
                "OSS 未配置 503 不修改状态；app.py --env-file/默认端口 5002 通过"
            )
        finally:
            server.shutdown()
            server.server_close()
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


def check_firmware_fast_refresh() -> list[str]:
    notes: list[str] = []
    lua = shutil.which("lua5.3") or shutil.which("lua")
    if not lua:
        notes.append("未找到 lua5.3/lua，跳过固件 A02 Fast v3 Lua 模拟测试")
        return notes
    firmware_dir = K8902_DIR / "firmware"
    config_example = (firmware_dir / "config.lua.example").read_text(encoding="utf-8")
    if "FAST_REFRESH = true" not in config_example:
        raise AssertionError("config.lua.example 默认应开启 FAST_REFRESH = true")
    if "AUTO_POLL_SECONDS = 300" not in config_example:
        raise AssertionError("config.lua.example 默认应设置 AUTO_POLL_SECONDS = 300")
    luac = shutil.which("luac5.3") or shutil.which("luac")
    if luac:
        for rel in (
            "main.lua",
            "fromlove.lua",
            "libs/a02fast_ist7601.lua",
            "libs/exepd_ist7601.lua",
            "config.lua.example",
        ):
            result = subprocess.run(
                [luac, "-p", str(firmware_dir / rel)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode != 0:
                raise AssertionError(
                    f"Lua 语法检查失败 {rel}：{result.stderr}\n{result.stdout}"
                )
    script = SERVER_DIR / "test_fast_refresh.lua"
    scenarios = [
        "driver",
        "fast_on",
        "fast_default",
        "fast_luac",
        "fast_lua_fallback",
        "fast_fallback",
        "fast_off",
        "legacy",
    ]
    for scenario in scenarios:
        try:
            result = subprocess.run(
                [lua, str(script), str(firmware_dir), scenario],
                capture_output=True,
                text=True,
                timeout=120,
            )
        except subprocess.TimeoutExpired as exc:
            raise AssertionError(f"固件 Lua 模拟超时：{scenario}") from exc
        if result.returncode != 0 or f"ok {scenario}" not in result.stdout:
            raise AssertionError(
                f"固件 Lua 模拟失败 {scenario}：\n"
                f"stdout={result.stdout}\nstderr={result.stderr}"
            )
    auto_poll_script = SERVER_DIR / "test_auto_poll.lua"
    auto_poll_scenarios = [
        "auto_new",
        "auto_no_new",
        "auto_disabled",
        "manual_reset",
        "psm_reboot",
        "maintenance_due",
    ]
    for scenario in auto_poll_scenarios:
        try:
            result = subprocess.run(
                [lua, str(auto_poll_script), str(firmware_dir), scenario],
                capture_output=True,
                text=True,
                timeout=120,
            )
        except subprocess.TimeoutExpired as exc:
            raise AssertionError(f"固件自动轮询 Lua 模拟超时：{scenario}") from exc
        if result.returncode != 0 or f"ok {scenario}" not in result.stdout:
            raise AssertionError(
                f"固件自动轮询 Lua 模拟失败 {scenario}：\n"
                f"stdout={result.stdout}\nstderr={result.stderr}"
            )
    ring_queue_script = SERVER_DIR / "test_ring_queue.lua"
    ring_queue_scenarios = [
        "cycle3",
        "cycle_multipage",
        "priority_new",
        "trim10",
        "legacy_cursor",
        "auto_poll",
    ]
    for scenario in ring_queue_scenarios:
        try:
            result = subprocess.run(
                [lua, str(ring_queue_script), str(firmware_dir), scenario],
                capture_output=True,
                text=True,
                timeout=120,
            )
        except subprocess.TimeoutExpired as exc:
            raise AssertionError(f"固件环形队列 Lua 模拟超时：{scenario}") from exc
        if result.returncode != 0 or f"ok {scenario}" not in result.stdout:
            raise AssertionError(
                f"固件环形队列 Lua 模拟失败 {scenario}：\n"
                f"stdout={result.stdout}\nstderr={result.stderr}"
            )
    notes.append(
        "固件 Lua 模拟：A02 Fast v3 转换（36 种合法原生字节/172800 字节帧/非法帧/方向开关）、"
        "Luatools/luatos-cli .luac 优先与 .lua 回退加载、"
        "清底+A/B 双相刷新时序与 SPI 相位数据、快刷异常自动回退 epd 全刷、"
        "FAST_REFRESH 默认开启/false 关闭开关、旧服务端模式，"
        "以及自动轮询到点取新信/无新信只取 manifest/0 关闭/手动侧键重置计时/"
        "自动轮询超时不误重启/电池 PSM+ 与 24 小时维护，"
        "以及最近 10 封环形队列（多页循环/新信优先/裁剪回绕/旧 cursor 兼容/自动轮询只推新信）"
        "全部通过"
    )
    return notes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="墨书 K8902 服务端自检")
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
        with _isolated_oss_env():
            render_notes = check_render(args.write_samples, shell_base)
            firmware_notes = check_firmware_fast_refresh()
            api_notes = check_api()
            long_notes = check_long_and_loop()
            oss_notes = check_oss_inbox()
            outbox_notes = check_oss_outbox()
            admin_notes = check_admin_queue()
    except (
        AssertionError,
        RenderError,
        FontError,
        OssError,
        OSError,
        sqlite3.Error,
    ) as exc:
        print(f"自检失败：{exc}", file=sys.stderr)
        return 1
    print("渲染自检通过：")
    for line in render_notes:
        print(f"  - {line}")
    print("固件 Lua 自检通过：")
    for line in firmware_notes:
        print(f"  - {line}")
    print("服务端自检通过：")
    for line in api_notes:
        print(f"  - {line}")
    for line in long_notes:
        print(f"  - {line}")
    for line in oss_notes:
        print(f"  - {line}")
    for line in outbox_notes:
        print(f"  - {line}")
    print("本地管理 API 自检通过：")
    for line in admin_notes:
        print(f"  - {line}")
    print(
        f"全部通过：帧大小 {FRAME_BYTES} 字节；缓冲区 {BUFFER_WIDTH}×{BUFFER_HEIGHT}；"
        f"短消息最多 {BODY_MAX_LINES} 行；来信一页最多 {ONE_PAGE_MAX_CHARS} 字，"
        f"字号 {LETTER_MIN_FONT_SIZE}–{LETTER_MAX_FONT_SIZE}px（基础 {LETTER_BASE_FONT_SIZE}px）。"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
