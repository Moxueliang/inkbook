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

import render as render_module  # noqa: E402
from app import create_app  # noqa: E402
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
    render_message,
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
        resp = client.get(f"/send/{invite}")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "写一封来自爱的信" in html and "来自 · 宝贝" in html, "投信页缺少标题或默认来源"
        assert client.get("/send/not-a-real-invite").status_code == 404
        notes.append("投信页 GET 200 / 无效链接 404")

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
    except (AssertionError, RenderError, FontError, OSError, sqlite3.Error) as exc:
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
