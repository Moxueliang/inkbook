#!/usr/bin/env python3
"""把一条「来自爱的信」渲染成合宙 K8902 电子工牌需要的 6 色 4-bit 索引点阵。

硬件事实（来自 openLuat/LuatOS `module/Air8902/factory` @ master）：
- 屏幕：JD7601，物理 480×720 竖屏，六色墨水屏，LuatOS Lua 5.3。
- 逻辑点阵缓冲区：720×480（stride 360 字节），`panel:drawIndex4(0, 0, 720, 480, bin)`。
- 帧大小：720×480/2 = 172800 字节，两像素/字节。
- 颜色索引：0 黑、1 白、2 黄、3 红、5 蓝、6 绿（0x4 非法）。

注意：本文件没有在真机上验证过。真机上若文字方向不对，改下面的
ROTATION / FLIP_X / FLIP_Y（或设置环境变量 LOVE_ROTATION 等）即可；
若颜色或亮度异常，优先检查 NIBBLE_ORDER。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

# ---------------------------------------------------------------------------
# 画布与缓冲区常量
# ---------------------------------------------------------------------------
DESIGN_WIDTH, DESIGN_HEIGHT = 480, 720   # 竖屏设计画布
BUFFER_WIDTH, BUFFER_HEIGHT = 720, 480   # K8902 逻辑点阵缓冲区
FRAME_BYTES = BUFFER_WIDTH * BUFFER_HEIGHT // 2  # 172800
STRIDE = BUFFER_WIDTH // 2                        # 360 字节/行

# ---------------------------------------------------------------------------
# 真机方向/打包配置（可改常量，也可用环境变量临时覆盖）
# ---------------------------------------------------------------------------
# ROTATION：顺时针旋转角度，把 480×720 竖屏设计图转成 720×480 缓冲区。
# 只支持 90 或 270；真机若显示方向不对，把 90 改成 270 试试。
ROTATION = 90
# 若旋转后仍出现镜像/倒置，可再打开 FLIP_X / FLIP_Y 微调。
FLIP_X = False
FLIP_Y = False
# 每字节内两个像素的写入顺序："high_first"（高半字节是左边像素）或 "low_first"。
NIBBLE_ORDER = "high_first"

# ---------------------------------------------------------------------------
# 颜色索引与预览色
# ---------------------------------------------------------------------------
COLOR_INDEX = {
    "black": 0,
    "white": 1,
    "yellow": 2,
    "red": 3,
    "blue": 5,
    "green": 6,
}
VALID_INDICES = frozenset(COLOR_INDEX.values())
# 0x4 是保留/非法索引，绝不能出现在输出里。

# 仅用于 PNG 预览的近似 RGB（真机颜色由面板决定）。
PREVIEW_RGB = {
    0: (28, 26, 24),
    1: (250, 247, 240),
    2: (230, 180, 46),
    3: (190, 58, 52),
    5: (58, 92, 152),
    6: (62, 128, 84),
}

MAX_TEXT_CHARS = 60
MAX_LABEL_CHARS = 12

DEFAULT_FONT = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
FALLBACK_FONT_PATHS = (
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
)

# 版式参数（基于 480×720 竖屏画布）
MARGIN_X = 48
HEADER_CENTER_Y = 86
ACCENT_Y = 124
BODY_TOP = 158
BODY_BOTTOM = 612
FOOTER_Y = 666
BODY_FONT_SIZES = (76, 68, 60, 54, 48, 42, 38, 34, 30)
LINE_HEIGHT_RATIO = 1.36
NO_LINE_START = set("，。！？、；：）」』】》〉…～,.!?;:)]}\"'%")
NO_LINE_END = set("（「『【《〈([{\"'")

_font_cache: dict[tuple[str, int, int], ImageFont.FreeTypeFont] = {}
_face_index_cache: dict[str, int] = {}


class RenderError(ValueError):
    """消息内容不合规或渲染参数错误（可直接展示给发信人）。"""


class FontError(RuntimeError):
    """中文字体缺失或无法加载。"""


# ---------------------------------------------------------------------------
# 文本与标签规范化
# ---------------------------------------------------------------------------
def normalize_text(raw: object) -> str:
    """清理来信正文，保留段内换行；空消息返回空字符串。"""
    if not isinstance(raw, str):
        return ""
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(
        ch for ch in text if ch == "\n" or ch == "\t" or (ord(ch) >= 32 and ch != "\x7f")
    )
    text = text.replace("\t", " ")
    lines = [line.strip() for line in text.split("\n")]
    text = "\n".join(lines).strip()
    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    return text


def normalize_label(raw: object, default: str = "爱你的人") -> str:
    """清理来源标签；空标签用 default，超长时温和截断。"""
    if not isinstance(raw, str):
        return default
    label = " ".join(raw.replace("\u3000", " ").split())
    label = "".join(ch for ch in label if ch.isprintable())
    if not label:
        return default
    if len(label) > MAX_LABEL_CHARS:
        label = label[: MAX_LABEL_CHARS - 1] + "…"
    return label


def validate_text(raw: object) -> str:
    """校验并返回清理后的正文；不合规时抛出礼貌的中文 RenderError。"""
    text = normalize_text(raw)
    if not text:
        raise RenderError("信里还没有字呢，写一句再寄出吧。")
    if len(text) > MAX_TEXT_CHARS:
        raise RenderError("这封信有点长，先写 60 字以内好吗？")
    return text


# ---------------------------------------------------------------------------
# 字体与画布
# ---------------------------------------------------------------------------
def _resolve_font_path() -> Path:
    override = os.environ.get("LOVE_FONT")
    if override:
        path = Path(override).expanduser()
        if not path.is_file():
            raise FontError(
                f"LOVE_FONT 指定的字体不存在：{path}。"
                "请检查环境变量 LOVE_FONT，或安装 Noto Sans CJK。"
            )
        return path
    candidates = (DEFAULT_FONT, *FALLBACK_FONT_PATHS)
    for candidate in candidates:
        path = Path(candidate)
        if path.is_file():
            return path
    raise FontError(
        "找不到中文字体。请安装 fonts-noto-cjk"
        f"（默认路径 {DEFAULT_FONT}），或设置环境变量 LOVE_FONT=/path/to/font.ttc。"
    )


def _pick_face_index(path: Path) -> int:
    key = str(path)
    cached = _face_index_cache.get(key)
    if cached is not None:
        return cached
    if path.suffix.lower() not in (".ttc", ".otc"):
        _face_index_cache[key] = 0
        return 0
    selected = 0
    for idx in range(12):
        try:
            probe = ImageFont.truetype(str(path), 12, index=idx)
        except OSError:
            break
        family = (probe.getname()[0] or "")
        tokens = family.replace("-", " ").split()
        if "SC" in tokens or "Simplified" in family:
            selected = idx
            break
    _face_index_cache[key] = selected
    return selected


def get_font(size: int) -> ImageFont.FreeTypeFont:
    path = _resolve_font_path()
    face_index = _pick_face_index(path)
    key = (str(path), size, face_index)
    cached = _font_cache.get(key)
    if cached is not None:
        return cached
    try:
        font = ImageFont.truetype(str(path), size=size, index=face_index)
    except OSError as exc:
        raise FontError(f"中文字体加载失败：{path}（{exc}）") from exc
    _font_cache[key] = font
    return font


def _new_canvas() -> Image.Image:
    palette = []
    for idx in range(256):
        palette.extend(PREVIEW_RGB.get(idx, (255, 0, 255)))
    image = Image.new("P", (DESIGN_WIDTH, DESIGN_HEIGHT), COLOR_INDEX["white"])
    image.putpalette(palette)
    return image


# ---------------------------------------------------------------------------
# 绘制
# ---------------------------------------------------------------------------
def _draw_heart(draw: ImageDraw.ImageDraw, cx: float, cy: float, height: float) -> None:
    r = height * 0.27
    left = (cx - r, cy - r * 0.55)
    right = (cx + r, cy - r * 0.55)
    draw.ellipse(
        [left[0] - r, left[1] - r, left[0] + r, left[1] + r],
        fill=COLOR_INDEX["red"],
    )
    draw.ellipse(
        [right[0] - r, right[1] - r, right[0] + r, right[1] + r],
        fill=COLOR_INDEX["red"],
    )
    draw.polygon(
        [
            (cx - 2 * r, cy - r * 0.15),
            (cx + 2 * r, cy - r * 0.15),
            (cx, cy + height * 0.55),
        ],
        fill=COLOR_INDEX["red"],
    )


def _draw_header(draw: ImageDraw.ImageDraw, label: str) -> None:
    label_text = f"来自 · {label}"
    heart_h = 20
    gap = 10
    max_width = DESIGN_WIDTH - 2 * MARGIN_X
    font = None
    text_w = 0.0
    for size in (26, 24, 22, 20, 18):
        font = get_font(size)
        text_w = font.getlength(label_text)
        if heart_h + gap + text_w <= max_width:
            break
    assert font is not None
    total = heart_h + gap + text_w
    start_x = (DESIGN_WIDTH - total) / 2
    _draw_heart(draw, start_x + heart_h / 2, HEADER_CENTER_Y, heart_h)
    draw.text(
        (start_x + heart_h + gap, HEADER_CENTER_Y),
        label_text,
        font=font,
        fill=COLOR_INDEX["black"],
        anchor="lm",
    )
    half = 22
    center = DESIGN_WIDTH // 2
    draw.rounded_rectangle(
        [center - half, ACCENT_Y, center + half, ACCENT_Y + 4],
        radius=2,
        fill=COLOR_INDEX["yellow"],
    )


def wrap_text(text: str, font: ImageFont.FreeTypeFont, max_width: float) -> list[str]:
    """按像素宽度逐字换行，并避免常见的行首/行尾标点。"""
    lines: list[str] = []
    for para in text.split("\n"):
        if para == "":
            lines.append("")
            continue
        current = ""
        for ch in para:
            trial = current + ch
            if not current or font.getlength(trial) <= max_width:
                current = trial
                continue
            if ch in NO_LINE_START:
                # 标点不能放行首：把上一行最后一个字一起带到下一行。
                if len(current) > 1:
                    lines.append(current[:-1].rstrip())
                    current = current[-1] + ch
                else:
                    lines.append(trial)
                    current = ""
            elif current and current[-1] in NO_LINE_END and len(current) > 1:
                lines.append(current[:-1])
                current = current[-1] + ch
            else:
                lines.append(current.rstrip())
                current = ch.lstrip()
        if current:
            lines.append(current)
    # 去掉段首/段尾意外产生的空行（最多保留一个空行）
    cleaned: list[str] = []
    for line in lines:
        if line == "" and (not cleaned or cleaned[-1] == ""):
            continue
        cleaned.append(line)
    while cleaned and cleaned[-1] == "":
        cleaned.pop()
    return cleaned or [""]


def _draw_body(draw: ImageDraw.ImageDraw, text: str) -> None:
    max_width = DESIGN_WIDTH - 2 * MARGIN_X
    max_height = BODY_BOTTOM - BODY_TOP

    chosen = None
    for size in BODY_FONT_SIZES:
        font = get_font(size)
        lines = wrap_text(text, font, max_width)
        line_height = round(size * LINE_HEIGHT_RATIO)
        total_height = line_height * len(lines)
        if total_height <= max_height and len(lines) <= 9:
            chosen = (font, lines, size, line_height, total_height)
            break
    if chosen is None:
        size = BODY_FONT_SIZES[-1]
        font = get_font(size)
        lines = wrap_text(text, font, max_width)
        line_height = round(size * LINE_HEIGHT_RATIO)
        chosen = (font, lines, size, line_height, line_height * len(lines))

    font, lines, _size, line_height, total_height = chosen
    start_y = BODY_TOP + max(0.0, (max_height - total_height) / 2)
    center_x = DESIGN_WIDTH // 2
    for i, line in enumerate(lines):
        if not line:
            continue
        y = start_y + i * line_height + line_height / 2
        draw.text(
            (center_x, y),
            line,
            font=font,
            fill=COLOR_INDEX["black"],
            anchor="mm",
        )


def _draw_footer(draw: ImageDraw.ImageDraw) -> None:
    font = get_font(19)
    draw.text(
        (DESIGN_WIDTH // 2, FOOTER_Y),
        "来自爱的信 · letters-from-love",
        font=font,
        fill=COLOR_INDEX["black"],
        anchor="mm",
    )


def render_image(text: object, from_label: object = "宝贝") -> Image.Image:
    """渲染竖屏 480×720 的 6 色索引图（mode=P，tobytes() 即颜色索引）。"""
    cleaned = validate_text(text)
    label = normalize_label(from_label)
    image = _new_canvas()
    draw = ImageDraw.Draw(image)
    _draw_header(draw, label)
    _draw_body(draw, cleaned)
    _draw_footer(draw)
    return image


# ---------------------------------------------------------------------------
# 旋转 / 打包 / 校验
# ---------------------------------------------------------------------------
def _parse_bool(value: object) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "on", "y")


def output_settings() -> dict:
    """读取当前生效的旋转/翻转/半字节顺序设置。"""
    rotation = int(os.environ.get("LOVE_ROTATION", ROTATION))
    flip_x = _parse_bool(os.environ.get("LOVE_FLIP_X", FLIP_X))
    flip_y = _parse_bool(os.environ.get("LOVE_FLIP_Y", FLIP_Y))
    nibble_order = os.environ.get("LOVE_NIBBLE_ORDER", NIBBLE_ORDER).strip().lower()
    if rotation not in (90, 270):
        raise RenderError("ROTATION 只支持 90 或 270（480×720 竖屏 → 720×480 缓冲区）。")
    if nibble_order not in ("high_first", "low_first"):
        raise RenderError("NIBBLE_ORDER 只支持 high_first 或 low_first。")
    return {
        "rotation": rotation,
        "flip_x": flip_x,
        "flip_y": flip_y,
        "nibble_order": nibble_order,
    }


def rotate_for_buffer(image: Image.Image, rotation: int) -> Image.Image:
    """按顺时针角度把竖屏设计图转成 720×480 逻辑缓冲区。"""
    if image.size != (DESIGN_WIDTH, DESIGN_HEIGHT):
        raise RenderError(
            f"设计画布应为 {DESIGN_WIDTH}×{DESIGN_HEIGHT}，实际为 {image.size[0]}×{image.size[1]}。"
        )
    if rotation == 90:
        # PIL 的 ROTATE_270 是逆时针 270° = 顺时针 90°
        buffer = image.transpose(Image.Transpose.ROTATE_270)
    elif rotation == 270:
        # 逆时针 90° = 顺时针 270°
        buffer = image.transpose(Image.Transpose.ROTATE_90)
    else:
        raise RenderError("ROTATION 只支持 90 或 270。")
    if buffer.size != (BUFFER_WIDTH, BUFFER_HEIGHT):
        raise RenderError(
            f"旋转后缓冲区应为 {BUFFER_WIDTH}×{BUFFER_HEIGHT}，实际为 {buffer.size[0]}×{buffer.size[1]}。"
        )
    return buffer


def image_to_frame(
    image: Image.Image,
    *,
    rotation: int | None = None,
    flip_x: bool | None = None,
    flip_y: bool | None = None,
    nibble_order: str | None = None,
) -> bytes:
    """把设计图转成 172800 字节的 4-bit 六色索引帧。"""
    settings = output_settings()
    rotation = settings["rotation"] if rotation is None else rotation
    flip_x = settings["flip_x"] if flip_x is None else flip_x
    flip_y = settings["flip_y"] if flip_y is None else flip_y
    nibble_order = settings["nibble_order"] if nibble_order is None else nibble_order

    if image.mode != "P":
        raise RenderError("渲染图必须是 P 模式索引图。")
    buffer = rotate_for_buffer(image, rotation)
    if flip_x:
        buffer = ImageOps.mirror(buffer)
    if flip_y:
        buffer = ImageOps.flip(buffer)
    if buffer.size != (BUFFER_WIDTH, BUFFER_HEIGHT):
        raise RenderError("逻辑缓冲区尺寸不是 720×480。")

    pixels = buffer.tobytes()
    if len(pixels) != BUFFER_WIDTH * BUFFER_HEIGHT:
        raise RenderError(f"解包后的像素数量不对：{len(pixels)}")
    invalid = set(pixels) - VALID_INDICES
    if invalid:
        raise RenderError(f"出现了非法的颜色索引：{sorted(invalid)}")

    if nibble_order == "high_first":
        frame = bytes((a << 4) | b for a, b in zip(pixels[0::2], pixels[1::2]))
    elif nibble_order == "low_first":
        frame = bytes((b << 4) | a for a, b in zip(pixels[0::2], pixels[1::2]))
    else:
        raise RenderError("NIBBLE_ORDER 只支持 high_first 或 low_first。")
    if len(frame) != FRAME_BYTES:
        raise RenderError(f"帧长度异常：{len(frame)}（应为 {FRAME_BYTES}）")
    return frame


def frame_to_pixels(frame: bytes, nibble_order: str | None = None) -> bytes:
    """把 172800 字节帧解回 720×480 的索引像素（供自检使用）。"""
    if len(frame) != FRAME_BYTES:
        raise RenderError(f"帧长度应为 {FRAME_BYTES}，实际为 {len(frame)}。")
    order = output_settings()["nibble_order"] if nibble_order is None else nibble_order
    if order not in ("high_first", "low_first"):
        raise RenderError("NIBBLE_ORDER 只支持 high_first 或 low_first。")
    out = bytearray(len(frame) * 2)
    for i, byte in enumerate(frame):
        if order == "high_first":
            first, second = byte >> 4, byte & 0x0F
        else:
            first, second = byte & 0x0F, byte >> 4
        out[2 * i] = first
        out[2 * i + 1] = second
    return bytes(out)


def validate_frame(frame: bytes) -> dict:
    """校验长度与像素索引合法性，返回统计信息；不合法时抛 RenderError。"""
    pixels = frame_to_pixels(frame)
    if len(pixels) != BUFFER_WIDTH * BUFFER_HEIGHT:
        raise RenderError(f"像素数量应为 {BUFFER_WIDTH * BUFFER_HEIGHT}，实际为 {len(pixels)}。")
    invalid = set(pixels) - VALID_INDICES
    if invalid:
        raise RenderError(f"出现了非法的颜色索引：{sorted(invalid)}")
    counts = {idx: 0 for idx in sorted(VALID_INDICES)}
    for value in pixels:
        counts[value] += 1
    return {
        "bytes": len(frame),
        "stride": STRIDE,
        "buffer": (BUFFER_WIDTH, BUFFER_HEIGHT),
        "pixels": len(pixels),
        "index_counts": counts,
    }


def render_message(text: object, from_label: object = "宝贝") -> tuple[bytes, Image.Image]:
    """渲染一条来信，返回 (172800 字节帧, 480×720 预览图)。"""
    image = render_image(text, from_label)
    frame = image_to_frame(image)
    return frame, image


def save_preview(image: Image.Image, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(str(path), format="PNG", optimize=True)


def save_buffer_preview(image: Image.Image, path: Path) -> None:
    """保存旋转后的 720×480 逻辑缓冲区预览（方便核对方向）。"""
    settings = output_settings()
    buffer = rotate_for_buffer(image, settings["rotation"])
    if settings["flip_x"]:
        buffer = ImageOps.mirror(buffer)
    if settings["flip_y"]:
        buffer = ImageOps.flip(buffer)
    path.parent.mkdir(parents=True, exist_ok=True)
    buffer.save(str(path), format="PNG", optimize=True)


# ---------------------------------------------------------------------------
# 自检与命令行
# ---------------------------------------------------------------------------
def _run_selftest() -> int:
    try:
        samples = [
            ("记得喝水", "宝贝"),
            ("今天也要开心，不用当最厉害的人。", "女儿"),
            ("改变永远都不晚", "自己"),
            ("你攒的是选择权，不是焦虑。", "漂流瓶"),
        ]
        for text, label in samples:
            frame, image = render_message(text, label)
            stats = validate_frame(frame)
            assert image.size == (DESIGN_WIDTH, DESIGN_HEIGHT)
            if stats["index_counts"][COLOR_INDEX["black"]] == 0:
                raise RenderError(f"样例「{text}」没有渲染出黑色文字。")
        # 边界：1 字、60 字、换行
        render_message("好", "宝贝")
        render_message("爱" * 60, "女儿")
        render_message("第一行\n第二行", "自己")
        for bad in ("", "   \n ", "爱" * 61):
            try:
                render_message(bad, "宝贝")
            except RenderError:
                pass
            else:
                raise RenderError(f"非法正文未被拦截：{bad!r}")
        frame, _ = render_message("记得喝水", "宝贝")
        stats = validate_frame(frame)
        print(
            "render.py 自检通过："
            f"{stats['bytes']} 字节，{stats['pixels']} 像素，"
            f"颜色计数 {stats['index_counts']}"
        )
        return 0
    except (RenderError, FontError) as exc:
        print(f"render.py 自检失败：{exc}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把一条「来自爱的信」渲染成 K8902 6 色 4-bit 172800 字节 .bin 点阵。"
    )
    parser.add_argument("--text", help="来信正文（1–60 字）")
    parser.add_argument("--from-label", default="宝贝", help="来源标签，如 宝贝/自己/漂流瓶/女儿")
    parser.add_argument("--out-bin", type=Path, help="输出 .bin 路径")
    parser.add_argument("--out-png", type=Path, help="输出 480×720 设计预览 PNG 路径")
    parser.add_argument("--out-buffer-png", type=Path, help="输出 720×480 旋转后缓冲区预览 PNG")
    parser.add_argument("--rotation", type=int, choices=(90, 270), help="覆盖 ROTATION（顺时针角度）")
    parser.add_argument("--flip-x", action="store_true", help="水平镜像逻辑缓冲区")
    parser.add_argument("--flip-y", action="store_true", help="垂直镜像逻辑缓冲区")
    parser.add_argument(
        "--nibble-order", choices=("high_first", "low_first"), help="覆盖 NIBBLE_ORDER"
    )
    parser.add_argument("--selftest", action="store_true", help="跑内置渲染自检")
    args = parser.parse_args(argv)

    if args.selftest:
        return _run_selftest()
    if args.text is None:
        parser.error("请提供 --text，或使用 --selftest。")

    try:
        if args.rotation is not None:
            os.environ["LOVE_ROTATION"] = str(args.rotation)
        if args.flip_x:
            os.environ["LOVE_FLIP_X"] = "1"
        if args.flip_y:
            os.environ["LOVE_FLIP_Y"] = "1"
        if args.nibble_order is not None:
            os.environ["LOVE_NIBBLE_ORDER"] = args.nibble_order

        frame, image = render_message(args.text, args.from_label)
        stats = validate_frame(frame)
        if args.out_bin:
            args.out_bin.parent.mkdir(parents=True, exist_ok=True)
            args.out_bin.write_bytes(frame)
        if args.out_png:
            save_preview(image, args.out_png)
        if args.out_buffer_png:
            save_buffer_preview(image, args.out_buffer_png)
    except (RenderError, FontError, OSError) as exc:
        print(f"渲染失败：{exc}", file=sys.stderr)
        return 2

    print(
        f"已渲染「{args.text}」（来自 · {normalize_label(args.from_label)}）："
        f"{stats['bytes']} 字节，索引计数 {stats['index_counts']}"
    )
    if args.out_bin:
        print(f"  .bin  -> {args.out_bin}")
    if args.out_png:
        print(f"  .png  -> {args.out_png}")
    if args.out_buffer_png:
        print(f"  buffer -> {args.out_buffer_png}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
