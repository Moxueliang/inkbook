#!/usr/bin/env python3
"""把一条「来自爱的信」渲染成合宙 K8902 电子工牌需要的 6 色 4-bit 索引点阵。

硬件事实（来自 openLuat/LuatOS `module/Air8902/factory` @ master）：
- 屏幕：JD7601，物理 480×720 竖屏，六色墨水屏，LuatOS Lua 5.3。
- 逻辑点阵缓冲区：720×480（stride 360 字节），`panel:drawIndex4(0, 0, 720, 480, bin)`。
- 帧大小：720×480/2 = 172800 字节，两像素/字节。
- 颜色索引：0 黑、1 白、2 黄、3 红、5 蓝、6 绿（0x4 非法）。

视觉方向（水墨信笺 / 国画风）：
- 宣纸白底、墨黑文字、大量留白；正文默认楷体（AR PL UKai CN），回退宋体 Noto Serif CJK SC，
  可用 LOVE_FONT 覆盖；
- 顶部来源做成落款样式：朱红小印章「信」+「来自 · 宝贝」；页脚小字 + 小印「爱」，不再是西式红心+黄线；
- 底部淡墨远山 + 云气 + 水纹 + 竹叶，右上角一笔很淡的水墨圆相；颜色以墨黑为主，只少量朱红、墨绿、淡青；
- 预览 PNG 允许平滑灰阶表现水墨（2× 超采样 + LANCZOS）；.bin 仍只用合法 6 色索引：
  文字/印章/竹叶/水纹等清晰元素按调色板最近色阈值映射，淡墨远山用 8×8 有序点阵疏密表现浓淡，
  不做随机抖动，保证文字边缘清晰、没有噪点；
- 中文按标点切句并均衡排成 1–3 行（长句再按行宽均衡拆分），避免行首标点、孤字成行和拆开常用短语。

注意：本文件没有在真机上验证过。真机上若文字方向不对，改下面的
ROTATION / FLIP_X / FLIP_Y（或设置环境变量 LOVE_ROTATION 等）即可；
若颜色或亮度异常，优先检查 NIBBLE_ORDER。
"""
from __future__ import annotations

import argparse
import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

# ---------------------------------------------------------------------------
# 画布与缓冲区常量
# ---------------------------------------------------------------------------
DESIGN_WIDTH, DESIGN_HEIGHT = 480, 720   # 竖屏设计画布
SUPERSAMPLE = 2                          # 2× 超采样绘制
CANVAS_WIDTH, CANVAS_HEIGHT = DESIGN_WIDTH * SUPERSAMPLE, DESIGN_HEIGHT * SUPERSAMPLE
BUFFER_WIDTH, BUFFER_HEIGHT = 720, 480   # K8902 逻辑点阵缓冲区
FRAME_BYTES = BUFFER_WIDTH * BUFFER_HEIGHT // 2  # 172800
STRIDE = BUFFER_WIDTH // 2                        # 360 字节/行

# ---------------------------------------------------------------------------
# 真机方向/打包配置（可改常量，也可用环境变量临时覆盖）
# ---------------------------------------------------------------------------
ROTATION = 90
FLIP_X = False
FLIP_Y = False
NIBBLE_ORDER = "high_first"

# ---------------------------------------------------------------------------
# 颜色索引与调色板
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

# 预览调色板（真机颜色由墨水屏面板决定）
PALETTE_RGB = {
    0: (32, 30, 27),     # 墨黑
    1: (247, 242, 231),  # 宣纸白
    2: (214, 170, 78),   # 黄（备用，默认版式不启用）
    3: (184, 58, 45),    # 朱红（印章）
    5: (112, 139, 143),  # 淡青（水纹）
    6: (84, 112, 82),    # 墨绿（竹叶）
}
PREVIEW_RGB = PALETTE_RGB
WHITE_INDEX = COLOR_INDEX["white"]
INK_INDEX = COLOR_INDEX["black"]
YELLOW_INDEX = COLOR_INDEX["yellow"]
RED_INDEX = COLOR_INDEX["red"]
BLUE_INDEX = COLOR_INDEX["blue"]
GREEN_INDEX = COLOR_INDEX["green"]
COVERAGE_THRESHOLD = 0.5

PAPER_RGB = PALETTE_RGB[WHITE_INDEX]
INK_RGB = PALETTE_RGB[INK_INDEX]
RED_RGB = PALETTE_RGB[RED_INDEX]
BLUE_RGB = PALETTE_RGB[BLUE_INDEX]
GREEN_RGB = PALETTE_RGB[GREEN_INDEX]

MAX_TEXT_CHARS = 60
MAX_LONG_TEXT_CHARS = 6000
MAX_TITLE_CHARS = 100
MAX_LABEL_CHARS = 12

# ---------------------------------------------------------------------------
# 字体：正文楷体→宋体→Sans；页眉/页脚/印章用宋体清晰小字
# ---------------------------------------------------------------------------
DEFAULT_BODY_FONT = "/usr/share/fonts/truetype/arphic/ukai.ttc"
BODY_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/arphic/ukai.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Medium.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-SemiBold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSerifCJK-Medium.ttc",
    "/usr/share/fonts/truetype/noto/NotoSerifCJK-Regular.ttc",
    # 找不到楷体/宋体时回退到 Sans
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Medium.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
)
HEADER_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/arphic/ukai.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Medium.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
)
FOOTER_FONT_CANDIDATES = (
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Medium.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/arphic/ukai.ttc",
)
SEAL_FONT_CANDIDATES = (
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-SemiBold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Medium.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc",
)
DEFAULT_UI_FONT = "/usr/share/fonts/opentype/noto/NotoSerifCJK-Medium.ttc"

# ---------------------------------------------------------------------------
# 版式参数（基于 480×720 竖屏画布，绘制时乘 SUPERSAMPLE）
# ---------------------------------------------------------------------------
HEADER_CENTER_Y = 78
HEADER_SEAL_SIZE = 26
HEADER_SEAL_CHAR = "信"
HEADER_FONT_SIZES = (24, 23, 22, 21, 20, 19, 18, 17, 16)
FOOTER_CENTER_Y = 674
FOOTER_FONT_SIZE = 16
FOOTER_SEAL_SIZE = 17
FOOTER_SEAL_CHAR = "爱"

BODY_MARGIN_X = 54
BODY_MAX_WIDTH = DESIGN_WIDTH - 2 * BODY_MARGIN_X  # 372
BODY_TOP = 140
BODY_BOTTOM = 548
BODY_CENTER_Y = 350.0
BODY_MAX_HEIGHT = BODY_BOTTOM - BODY_TOP  # 408
BODY_MAX_LINES = 6
BODY_MAX_SIZE = 68
BODY_MIN_SIZE = 22
BODY_SIZE_STEP = 2
PUNCT_LAYOUT_MIN_SIZE = 32
LINE_HEIGHT_RATIO = 1.55

# 来信/长信版式：大字、干净、收缩背景装饰。
# 基础字号 32px（自适应 30–48px），左右边距 28px，一页最多约 150 字。
ONE_PAGE_MAX_CHARS = 150
LETTER_MAX_CHARS = ONE_PAGE_MAX_CHARS
LONG_BODY_MARGIN_X = 28
LONG_BODY_MAX_WIDTH = DESIGN_WIDTH - 2 * LONG_BODY_MARGIN_X  # 424
LETTER_BASE_FONT_SIZE = 32
LETTER_MIN_FONT_SIZE = 30
LETTER_MAX_FONT_SIZE = 48
LETTER_LINE_HEIGHT_RATIO = 1.45
LONG_BODY_FONT_SIZE = LETTER_BASE_FONT_SIZE
LONG_LINE_HEIGHT = round(LETTER_BASE_FONT_SIZE * LETTER_LINE_HEIGHT_RATIO)  # 46
LONG_BODY_TOP = 88
LONG_BODY_BOTTOM = 652
LONG_BODY_MAX_HEIGHT = LONG_BODY_BOTTOM - LONG_BODY_TOP  # 564
LONG_MAX_LINES = 12
LONG_PARAGRAPH_GAP = 1
LONG_HEADER_FROM_Y = 22
LONG_HEADER_FROM_FONT_SIZE = 14
LONG_HEADER_SEAL_SIZE = 16
LONG_TITLE_Y = 46
LONG_TITLE_MAX_SIZE = 20
LONG_TITLE_MIN_SIZE = 14
LONG_FOOTER_TEXT_SIZE = 14
LONG_FOOTER_PAGE_SIZE = 22
LONG_FOOTER_MARGIN_X = 28
LONG_FOOTER_CENTER_Y = 686

# 水墨装饰区域
MOUNTAIN_TOP = 552
MOUNTAIN_BOTTOM = 656
ENSO_CENTER = (402.0, 158.0)
ENSO_RADIUS = 34.0

# ---------------------------------------------------------------------------
# 中文排版规则
# ---------------------------------------------------------------------------
CLAUSE_BREAKS = set("，。！？；：、,.!?;:…")
CLOSING_PUNCT = set("，。！？；：、,.!?;:…」』】》〉）)]}\"'”’%")
NO_LINE_START = set(CLOSING_PUNCT)
OPENING_PUNCT = set("（「『【《〈([{\"'“‘")
NO_LINE_END = set(OPENING_PUNCT)
AVOID_LINE_START = set("的了吗呢吧啊呀着过地得们")
PROTECTED_PHRASES = (
    "好好吃饭",
    "记得喝水",
    "早点回家",
    "不要太努力",
    "改变永远都不晚",
    "选择权",
    "最厉害",
    "还没有发",
    "正在路上",
    "有些话",
    "来自爱的信",
    "letters-from-love",
    "一起",
    "我们",
    "可以",
    "因为",
    "所以",
    "但是",
    "如果",
    "已经",
    "自己",
    "照顾",
    "晚安",
    "早安",
    "加油",
    "注意身体",
    "路上小心",
)

_font_cache: dict[tuple[str, str, int, int], ImageFont.FreeTypeFont] = {}
_face_index_cache: dict[str, int] = {}
_resolved_font_path_cache: dict[str, Path] = {}
_rgb_index_cache: dict[int, int] = {}
_wash_cache: dict[str, object] = {}
_letter_wash_cache: dict[str, object] = {}

# 8×8 Bayer 有序点阵阈值（用于远山淡墨疏密）
_BAYER8 = (
    (0, 32, 8, 40, 2, 34, 10, 42),
    (48, 16, 56, 24, 50, 18, 58, 26),
    (12, 44, 4, 36, 14, 46, 6, 38),
    (60, 28, 52, 20, 62, 30, 54, 22),
    (3, 35, 11, 43, 1, 33, 9, 41),
    (51, 19, 59, 27, 49, 17, 57, 25),
    (15, 47, 7, 39, 13, 45, 5, 37),
    (63, 31, 55, 23, 61, 29, 53, 21),
)


class RenderError(ValueError):
    """消息内容不合规或渲染参数错误（可直接展示给发信人）。"""


class FontError(RuntimeError):
    """中文字体缺失或无法加载。"""


# ---------------------------------------------------------------------------
# 文本与标签规范化
# ---------------------------------------------------------------------------
def normalize_text(raw: object) -> str:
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
    text = normalize_text(raw)
    if not text:
        raise RenderError("信里还没有字呢，写一句再寄出吧。")
    if len(text) > MAX_TEXT_CHARS:
        raise RenderError("这封信有点长，先写 60 字以内好吗？")
    return text


def normalize_title(raw: object) -> str:
    """规范化长信标题（可选，最多 MAX_TITLE_CHARS 字）。"""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise RenderError("标题格式不太对。")
    title = " ".join(raw.replace("\u3000", " ").split())
    title = "".join(ch for ch in title if ch.isprintable())
    if len(title) > MAX_TITLE_CHARS:
        raise RenderError(f"标题最多 {MAX_TITLE_CHARS} 个字。")
    return title


def validate_long_text(raw: object) -> str:
    """校验长信正文：允许空行分段，1–MAX_LONG_TEXT_CHARS 字。"""
    text = normalize_text(raw)
    if not text:
        raise RenderError("信里还没有字呢，写一句再寄出吧。")
    if len(text) > MAX_LONG_TEXT_CHARS:
        raise RenderError(
            f"这封信太长了，最多 {MAX_LONG_TEXT_CHARS} 字，可以分几封寄出。"
        )
    return text


# ---------------------------------------------------------------------------
# 字体解析
# ---------------------------------------------------------------------------
def _role_candidates(role: str) -> tuple[str, ...]:
    if role == "body":
        return BODY_FONT_CANDIDATES
    if role == "header":
        return HEADER_FONT_CANDIDATES
    if role == "footer":
        return FOOTER_FONT_CANDIDATES
    if role == "seal":
        return SEAL_FONT_CANDIDATES
    raise RenderError(f"未知字体角色：{role}")


def _resolve_font_path(role: str = "body") -> Path:
    cached = _resolved_font_path_cache.get(role)
    if cached is not None:
        return cached

    env_name = "LOVE_FONT" if role == "body" else "LOVE_UI_FONT"
    override = os.environ.get(env_name)
    if override:
        path = Path(override).expanduser()
        if not path.is_file():
            raise FontError(
                f"{env_name} 指定的字体不存在：{path}。"
                f"请检查环境变量 {env_name}，或安装楷体 ukai / Noto Serif CJK / Noto Sans CJK 字体。"
            )
        _resolved_font_path_cache[role] = path
        return path

    for candidate in _role_candidates(role):
        path = Path(candidate)
        if path.is_file():
            _resolved_font_path_cache[role] = path
            return path

    if role in ("header", "footer", "seal"):
        # 界面字体缺失时退回正文字体
        try:
            return _resolve_font_path("body")
        except FontError:
            pass

    raise FontError(
        "找不到中文字体。请安装 AR PL UKai 楷体或 fonts-noto-cjk"
        f"（默认优先 {DEFAULT_BODY_FONT}，其次 Noto Serif CJK SC，再回退 Noto Sans CJK），"
        "或设置环境变量 LOVE_FONT=/path/to/font.ttc。"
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
        family = probe.getname()[0] or ""
        tokens = family.replace("-", " ").split()
        if "SC" in tokens or "CN" in tokens or "Simplified" in family:
            selected = idx
            break
    _face_index_cache[key] = selected
    return selected


def get_font(size: int, role: str = "body") -> ImageFont.FreeTypeFont:
    """按设计像素尺寸加载 2× 超采样字体。"""
    if size <= 0:
        raise RenderError(f"字体尺寸必须为正数：{size}")
    path = _resolve_font_path(role)
    face_index = _pick_face_index(path)
    scaled_size = int(round(size * SUPERSAMPLE))
    key = (role, str(path), scaled_size, face_index)
    cached = _font_cache.get(key)
    if cached is not None:
        return cached
    try:
        font = ImageFont.truetype(str(path), size=scaled_size, index=face_index)
    except OSError as exc:
        raise FontError(f"中文字体加载失败：{path}（{exc}）") from exc
    _font_cache[key] = font
    return font


def font_info() -> dict:
    """返回正文/页眉/页脚/印章实际使用的字体路径（供自检与排查）。"""
    return {
        "body": str(_resolve_font_path("body")),
        "header": str(_resolve_font_path("header")),
        "footer": str(_resolve_font_path("footer")),
        "seal": str(_resolve_font_path("seal")),
    }


def _palette_bytes() -> list[int]:
    palette: list[int] = []
    for idx in range(256):
        palette.extend(PALETTE_RGB.get(idx, (255, 0, 255)))
    return palette


# ---------------------------------------------------------------------------
# 中文排版：按标点切句 + 均衡分行 + 长句均衡拆分
# ---------------------------------------------------------------------------
@dataclass
class BodyLayout:
    font: ImageFont.FreeTypeFont
    lines: list[str]
    size: int
    line_height: int
    total_height: int


def split_clauses(paragraph: str) -> list[str]:
    clauses: list[str] = []
    start = 0
    i = 0
    n = len(paragraph)
    while i < n:
        ch = paragraph[i]
        is_break = ch in CLAUSE_BREAKS
        if (
            is_break
            and ch in ",."
            and 0 < i < n - 1
            and paragraph[i - 1].isdigit()
            and paragraph[i + 1].isdigit()
        ):
            is_break = False
        if not is_break:
            i += 1
            continue
        j = i + 1
        while j < n and (paragraph[j] in CLAUSE_BREAKS or paragraph[j] in CLOSING_PUNCT):
            j += 1
        k = j
        while k < n and paragraph[k].isspace():
            k += 1
        piece = paragraph[start:k].lstrip()
        if piece.strip():
            clauses.append(piece)
        start = k
        i = k
    rest = paragraph[start:].strip()
    if rest:
        clauses.append(rest)
    return clauses


def _combine_paragraph_options(
    paragraph_options: list[dict[int, tuple[float, list[str]]]],
    max_lines: int,
) -> list[str] | None:
    combined: dict[int, tuple[float, list[str]]] = {0: (0.0, [])}
    for options in paragraph_options:
        new_combined: dict[int, tuple[float, list[str]]] = {}
        for used, (cost, lines) in combined.items():
            for k, (para_cost, para_lines) in options.items():
                total_k = used + k
                if total_k > max_lines:
                    continue
                total_cost = cost + para_cost
                current = new_combined.get(total_k)
                if current is None or total_cost < current[0]:
                    new_combined[total_k] = (total_cost, lines + para_lines)
        if not new_combined:
            return None
        combined = new_combined
    best_k = min(combined, key=lambda k: (combined[k][0], k))
    return combined[best_k][1]


def _clause_options(
    paragraph: str,
    font: ImageFont.FreeTypeFont,
    max_width: float,
    max_lines: int,
) -> dict[int, tuple[float, list[str]]] | None:
    clauses = split_clauses(paragraph)
    if not clauses:
        return None
    m = len(clauses)
    line_info: dict[tuple[int, int], tuple[str, float]] = {}
    for i in range(m):
        for j in range(i + 1, m + 1):
            text = "".join(clauses[i:j]).rstrip()
            if not text:
                continue
            width = font.getlength(text)
            if width <= max_width + 0.5:
                line_info[(i, j)] = (text, width)
            else:
                break
    for i in range(m):
        if (i, i + 1) not in line_info:
            return None

    inf = float("inf")
    dp = [[inf] * (max_lines + 1) for _ in range(m + 1)]
    parent: list[list[tuple[int, str] | None]] = [[None] * (max_lines + 1) for _ in range(m + 1)]
    dp[0][0] = 0.0
    line_penalty = (max_width**2) * 0.06
    orphan_penalty = (max_width**2) * 0.9
    total_visible = len(paragraph.strip())

    for i in range(m):
        for k in range(max_lines):
            base = dp[i][k]
            if base == inf:
                continue
            for j in range(i + 1, m + 1):
                info = line_info.get((i, j))
                if info is None:
                    break
                text, width = info
                cost = base + (max_width - width) ** 2 + line_penalty
                visible = text.strip()
                if len(visible) == 1 and total_visible > 1:
                    cost += orphan_penalty
                if all(ch in CLOSING_PUNCT or ch.isspace() for ch in visible):
                    cost += orphan_penalty
                if cost < dp[j][k + 1]:
                    dp[j][k + 1] = cost
                    parent[j][k + 1] = (i, text)

    options: dict[int, tuple[float, list[str]]] = {}
    for k in range(1, max_lines + 1):
        if dp[m][k] == inf:
            continue
        lines: list[str] = []
        pos, lines_left = m, k
        while pos > 0:
            entry = parent[pos][lines_left]
            assert entry is not None
            prev, text = entry
            lines.append(text)
            pos, lines_left = prev, lines_left - 1
        lines.reverse()
        options[k] = (dp[m][k], lines)
    return options or None


def _layout_clauses(
    paragraphs: list[str],
    font: ImageFont.FreeTypeFont,
    max_width: float,
    max_lines: int,
) -> list[str] | None:
    para_options = []
    for paragraph in paragraphs:
        options = _clause_options(paragraph, font, max_width, max_lines)
        if not options:
            return None
        para_options.append(options)
    return _combine_paragraph_options(para_options, max_lines)


def _protected_boundaries(paragraph: str) -> set[int]:
    boundaries: set[int] = set()
    for phrase in PROTECTED_PHRASES:
        start = 0
        while True:
            idx = paragraph.find(phrase, start)
            if idx < 0:
                break
            for pos in range(idx + 1, idx + len(phrase)):
                if 0 < pos < len(paragraph):
                    boundaries.add(pos)
            start = idx + 1
    return boundaries


def _break_penalty(
    paragraph: str,
    pos: int,
    protected: set[int],
    max_width: float,
) -> float:
    prev_ch = paragraph[pos - 1]
    next_ch = paragraph[pos]
    inf = float("inf")
    if next_ch in CLOSING_PUNCT or next_ch in NO_LINE_START:
        return inf
    if prev_ch in OPENING_PUNCT or prev_ch in NO_LINE_END:
        return inf
    if next_ch.isspace():
        return inf

    unit = max_width**2
    penalty = 0.0
    if (
        prev_ch.isascii()
        and next_ch.isascii()
        and prev_ch.isalnum()
        and next_ch.isalnum()
    ):
        penalty += unit * 1.5
    if prev_ch in CLAUSE_BREAKS or prev_ch in CLOSING_PUNCT:
        pass
    elif prev_ch.isspace():
        penalty += unit * 0.02
    else:
        penalty += unit * 0.12
    if pos in protected:
        penalty += unit * 0.8
    if prev_ch == next_ch:
        penalty += unit * 0.45
    if next_ch in AVOID_LINE_START:
        penalty += unit * 0.18
    return penalty


def _char_options(
    paragraph: str,
    font: ImageFont.FreeTypeFont,
    max_width: float,
    max_lines: int,
) -> dict[int, tuple[float, list[str]]] | None:
    n = len(paragraph)
    if n == 0:
        return None
    char_widths = [font.getlength(ch) for ch in paragraph]
    total_width = sum(char_widths)
    if total_width <= 0:
        return None
    if math.ceil((total_width - 1e-6) / max_width) > max_lines:
        return None

    protected = _protected_boundaries(paragraph)
    inf = float("inf")
    dp = [[inf] * (max_lines + 1) for _ in range(n + 1)]
    parent: list[list[tuple[int, str] | None]] = [[None] * (max_lines + 1) for _ in range(n + 1)]
    dp[0][0] = 0.0

    unit = max_width**2
    line_penalty = unit * 0.08
    orphan_penalty = unit * 1.1
    total_visible = len(paragraph.strip())

    for i in range(n):
        for k in range(max_lines):
            base = dp[i][k]
            if base == inf:
                continue
            for j in range(i + 1, n + 1):
                raw = paragraph[i:j]
                text = raw.strip()
                if not text:
                    continue
                width = font.getlength(raw.rstrip())
                if width > max_width + 0.5:
                    if j < n and paragraph[j].isspace():
                        continue
                    break
                cost = base + (max_width - width) ** 2 + line_penalty
                if len(text) == 1 and total_visible > 1:
                    cost += orphan_penalty
                if i > 0:
                    penalty = _break_penalty(paragraph, i, protected, max_width)
                    if penalty == inf:
                        continue
                    cost += penalty
                if cost < dp[j][k + 1]:
                    dp[j][k + 1] = cost
                    parent[j][k + 1] = (i, text)

    options: dict[int, tuple[float, list[str]]] = {}
    for k in range(1, max_lines + 1):
        if dp[n][k] == inf:
            continue
        lines: list[str] = []
        pos, lines_left = n, k
        while pos > 0:
            entry = parent[pos][lines_left]
            assert entry is not None
            prev, text = entry
            lines.append(text)
            pos, lines_left = prev, lines_left - 1
        lines.reverse()
        options[k] = (dp[n][k], lines)
    return options or None


def _layout_chars(
    paragraphs: list[str],
    font: ImageFont.FreeTypeFont,
    max_width: float,
    max_lines: int,
) -> list[str] | None:
    para_options = []
    for paragraph in paragraphs:
        options = _char_options(paragraph, font, max_width, max_lines)
        if not options:
            return None
        para_options.append(options)
    return _combine_paragraph_options(para_options, max_lines)


def _plan_body(text: str) -> BodyLayout:
    cleaned = validate_text(text)
    paragraphs = [p.strip() for p in cleaned.split("\n") if p.strip()]
    if not paragraphs:
        paragraphs = [cleaned.strip()]
    max_width_scaled = BODY_MAX_WIDTH * SUPERSAMPLE
    total_chars = sum(len(p) for p in paragraphs)
    fallback_lines = min(
        BODY_MAX_LINES, max(len(paragraphs), 2, math.ceil(total_chars / 10))
    )
    clause_lines_cap = min(
        BODY_MAX_LINES, max(len(paragraphs), 3, math.ceil(total_chars / 10))
    )

    for size in range(BODY_MAX_SIZE, PUNCT_LAYOUT_MIN_SIZE - 1, -BODY_SIZE_STEP):
        font = get_font(size, "body")
        lines = _layout_clauses(paragraphs, font, max_width_scaled, clause_lines_cap)
        if lines is not None:
            line_height = round(size * LINE_HEIGHT_RATIO)
            total_height = line_height * len(lines)
            if len(lines) <= clause_lines_cap and total_height <= BODY_MAX_HEIGHT:
                return BodyLayout(font, lines, size, line_height, total_height)

    for size in range(BODY_MAX_SIZE, BODY_MIN_SIZE - 1, -BODY_SIZE_STEP):
        font = get_font(size, "body")
        lines = _layout_chars(paragraphs, font, max_width_scaled, fallback_lines)
        if lines is not None:
            line_height = round(size * LINE_HEIGHT_RATIO)
            total_height = line_height * len(lines)
            if len(lines) <= fallback_lines and total_height <= BODY_MAX_HEIGHT:
                return BodyLayout(font, lines, size, line_height, total_height)

    raise RenderError("这段文字暂时排不下，试试再短一点？")


def layout_body(text: object) -> dict:
    """返回正文排版结果（供自检检查断行/字号）。"""
    layout = _plan_body(str(text))
    return {
        "size": layout.size,
        "lines": list(layout.lines),
        "line_height": layout.line_height,
        "total_height": layout.total_height,
    }


# ---------------------------------------------------------------------------
# 来信排版：大字号自适应（30–48px）+ 均衡断行/分页（每页一屏）
# ---------------------------------------------------------------------------
@dataclass
class LongPageLayout:
    page_no: int
    page_count: int
    lines: list[str]
    new_paragraph: list[bool]
    text: str
    char_count: int
    font_size: int = LETTER_BASE_FONT_SIZE
    line_height: int = LONG_LINE_HEIGHT


@dataclass
class RenderedPage:
    frame: bytes
    image: Image.Image | None
    page_no: int
    page_count: int
    text: str
    lines: list[str]
    char_count: int
    font_size: int = LETTER_BASE_FONT_SIZE
    line_height: int = LONG_LINE_HEIGHT


def _wrap_paragraph_long(
    paragraph: str,
    font: ImageFont.FreeTypeFont,
    max_width: float,
) -> list[str]:
    """把一段文字按字体度量均衡折行（标点优先、避免孤字与拆开常用短语）。"""
    paragraph = " ".join(paragraph.split())
    if not paragraph:
        return []
    if font.getlength(paragraph) <= max_width + 0.5:
        return [paragraph]

    n = len(paragraph)
    char_widths = [font.getlength(ch) for ch in paragraph]
    prefix = [0.0] * (n + 1)
    for idx, width in enumerate(char_widths):
        prefix[idx + 1] = prefix[idx] + width

    protected = _protected_boundaries(paragraph)
    inf = float("inf")
    dp = [inf] * (n + 1)
    prev_idx = [-1] * (n + 1)
    prev_line = [""] * (n + 1)
    dp[0] = 0.0
    unit = max_width**2
    line_penalty = unit * 0.06
    orphan_penalty = unit * 1.0

    for i in range(n):
        base = dp[i]
        if base == inf or paragraph[i].isspace():
            continue
        j = i + 1
        while j <= n and j - i <= 80:
            end = j
            while end > i and paragraph[end - 1].isspace():
                end -= 1
            if end <= i:
                j += 1
                continue
            width = prefix[end] - prefix[i]
            if width > max_width + 0.5:
                break
            k = j
            while k < n and paragraph[k].isspace():
                k += 1
            line_text = paragraph[i:end]
            is_last = k == n
            cost = base + (max_width - width) ** 2 + line_penalty
            if not is_last:
                penalty = _break_penalty(paragraph, k, protected, max_width)
                if penalty == inf:
                    j += 1
                    continue
                cost += penalty
            else:
                if len(line_text) == 1 and n > 1:
                    cost += orphan_penalty
                if width < 0.32 * max_width and i > 0:
                    cost += orphan_penalty * 0.5
            if cost < dp[k] - 1e-9:
                dp[k] = cost
                prev_idx[k] = i
                prev_line[k] = line_text
            j += 1

    if dp[n] != inf:
        lines: list[str] = []
        pos = n
        while pos > 0:
            start = prev_idx[pos]
            if start < 0:
                break
            lines.append(prev_line[pos])
            pos = start
        lines.reverse()
        if "".join("".join(lines).split()) == "".join(paragraph.split()):
            return lines

    # 极窄画布或异常文本的兜底贪心折行
    lines = []
    current = ""
    for ch in paragraph:
        if font.getlength(current + ch) > max_width + 0.5 and current:
            lines.append(current.rstrip())
            current = ch.lstrip()
        else:
            current += ch
    if current.strip():
        lines.append(current.strip())
    return lines


def _letter_line_height(font_size: int) -> int:
    return max(1, round(font_size * LETTER_LINE_HEIGHT_RATIO))


def _wrap_letter_entries(
    paragraphs: list[str],
    font: ImageFont.FreeTypeFont,
    max_width: float,
) -> list[tuple[str, int]]:
    entries: list[tuple[str, int]] = []
    for para_index, paragraph in enumerate(paragraphs):
        for line in _wrap_paragraph_long(paragraph, font, max_width):
            entries.append((line, para_index))
    return entries


def _letter_entries_height(
    entries: list[tuple[str, int]], line_height: int, gap: int
) -> int:
    if not entries:
        return 0
    transitions = sum(
        1
        for idx in range(1, len(entries))
        if entries[idx][1] != entries[idx - 1][1]
    )
    return len(entries) * line_height + transitions * gap


def _max_lines_for_font(font_size: int) -> int:
    line_height = _letter_line_height(font_size)
    gap = LONG_PARAGRAPH_GAP
    lines = 1
    while lines * line_height + max(0, lines - 1) * gap <= LONG_BODY_MAX_HEIGHT:
        lines += 1
    return max(1, lines - 1)


def _build_letter_page(
    chunk: list[tuple[str, int]],
    *,
    page_no: int,
    page_count: int,
    font_size: int,
    line_height: int,
) -> LongPageLayout:
    lines: list[str] = []
    new_paragraph: list[bool] = []
    for offset, (line, para_index) in enumerate(chunk):
        lines.append(line)
        if offset == 0:
            new_paragraph.append(False)
        else:
            new_paragraph.append(para_index != chunk[offset - 1][1])

    parts: list[str] = []
    current: list[str] = []
    previous_para: int | None = None
    for line, para_index in chunk:
        if previous_para is not None and para_index != previous_para:
            parts.append("".join(current))
            current = []
        current.append(line)
        previous_para = para_index
    if current:
        parts.append("".join(current))
    return LongPageLayout(
        page_no=page_no,
        page_count=page_count,
        lines=lines,
        new_paragraph=new_paragraph,
        text="\n".join(parts),
        char_count=sum(len(line) for line in lines),
        font_size=font_size,
        line_height=line_height,
    )


def layout_long_pages(
    text: object,
    from_label: object = "宝贝",
    title: object = "",
) -> list[LongPageLayout]:
    """把来信排版成一页或多页：单页自动放大字号，超过一页用 32px 大字均衡分页。"""
    cleaned = validate_long_text(text)
    normalize_label(from_label)
    normalize_title(title)

    max_width = LONG_BODY_MAX_WIDTH * SUPERSAMPLE
    paragraphs = [p.strip() for p in cleaned.split("\n") if p.strip()]
    if not paragraphs:
        paragraphs = [cleaned.strip()]

    # 一页内能放下：从最大字号往下找，找到能装下的最大字号（30–48px）。
    if len(cleaned) <= ONE_PAGE_MAX_CHARS:
        for size in range(LETTER_MAX_FONT_SIZE, LETTER_MIN_FONT_SIZE - 1, -1):
            font = get_font(size, "body")
            entries = _wrap_letter_entries(paragraphs, font, max_width)
            if not entries:
                continue
            line_height = _letter_line_height(size)
            if (
                _letter_entries_height(entries, line_height, LONG_PARAGRAPH_GAP)
                <= LONG_BODY_MAX_HEIGHT
            ):
                page = _build_letter_page(
                    entries,
                    page_no=1,
                    page_count=1,
                    font_size=size,
                    line_height=line_height,
                )
                page.text = cleaned
                return [page]

    # 超过一页（或极端分段无法单页放下）：基础大字号 32px，按行均衡分页。
    size = LETTER_BASE_FONT_SIZE
    font = get_font(size, "body")
    line_height = _letter_line_height(size)
    entries = _wrap_letter_entries(paragraphs, font, max_width)
    if not entries:
        entries = [(cleaned.strip(), 0)]

    total_lines = len(entries)
    max_lines = max(1, _max_lines_for_font(size))
    page_count = max(1, math.ceil(total_lines / max_lines))
    pages: list[LongPageLayout] = []
    cursor = 0
    for page_index in range(page_count):
        remaining_pages = page_count - page_index
        remaining_lines = total_lines - cursor
        take = math.ceil(remaining_lines / remaining_pages)
        chunk = entries[cursor : cursor + take]
        pages.append(
            _build_letter_page(
                chunk,
                page_no=page_index + 1,
                page_count=page_count,
                font_size=size,
                line_height=line_height,
            )
        )
        cursor += take
    if len(pages) == 1:
        pages[0].text = cleaned
    return pages


# ---------------------------------------------------------------------------
# 水墨装饰：密度场（预览平滑灰阶 + 点阵有序疏密共用）
# ---------------------------------------------------------------------------
def _far_ridge(x: float) -> float:
    return (
        604
        - 22 * math.exp(-(((x - 105) / 55) ** 2))
        - 15 * math.exp(-(((x - 355) / 65) ** 2))
        - 6 * math.exp(-(((x - 465) / 42) ** 2))
        + 2 * math.sin(x / 24)
    )


def _mid_ridge(x: float) -> float:
    return (
        622
        - 14 * math.exp(-(((x - 45) / 50) ** 2))
        - 13 * math.exp(-(((x - 235) / 60) ** 2))
        - 10 * math.exp(-(((x - 420) / 55) ** 2))
        + 2.5 * math.sin(x / 31 + 1)
    )


def _near_ridge(x: float) -> float:
    return (
        637
        - 8 * math.exp(-(((x - 18) / 45) ** 2))
        - 6 * math.exp(-(((x - 470) / 40) ** 2))
        - 3 * math.sin(x / 28)
    )


def _mountain_density(x: float, y: float) -> float:
    density = 0.0
    for ridge_fn, base, depth in (
        (_far_ridge, 0.32, 28.0),
        (_mid_ridge, 0.44, 30.0),
        (_near_ridge, 0.52, 22.0),
    ):
        ridge = ridge_fn(x)
        if y >= ridge:
            fade = max(0.0, 1.0 - (y - ridge) / depth)
            if fade > 0:
                value = base * (0.58 + 0.42 * fade) * fade
                if value > density:
                    density = value
    if density <= 0:
        return 0.0
    # 轻微皴擦纹理，让淡墨有笔触而不是纯渐变
    texture = 0.86 + 0.14 * math.sin(x * 0.17 + y * 0.23) * math.sin(y * 0.11 + 0.7)
    density *= texture
    # 两带云气/水雾留白
    mist = 1.0
    band1 = 611 + 3 * math.sin(x / 40)
    band2 = 632 + 2 * math.sin(x / 36 + 1.5)
    mist -= 0.82 * math.exp(-(((y - band1) / 4.2) ** 2))
    mist -= 0.78 * math.exp(-(((y - band2) / 3.4) ** 2))
    density *= max(0.0, mist)
    return density


def _enso_density(x: float, y: float) -> float:
    cx, cy = ENSO_CENTER
    dx, dy = x - cx, y - cy
    dist = math.hypot(dx, dy)
    if dist < ENSO_RADIUS - 8 or dist > ENSO_RADIUS + 8:
        return 0.0
    angle = math.atan2(dy, dx)
    # 留一个缺口，像一笔未合拢的水墨圆相
    gap_center = 2.45
    d_ang = abs((angle - gap_center + math.pi) % (2 * math.pi) - math.pi)
    gap = min(1.0, max(0.0, (d_ang - 0.22) / 0.42))
    if gap <= 0:
        return 0.0
    thickness = 2.7 + 0.8 * math.sin(angle * 1.4 + 0.4)
    ring = math.exp(-(((dist - ENSO_RADIUS) / thickness) ** 2)) * gap
    return 0.30 * ring


def _wash_density(x: float, y: float) -> float:
    density = 0.0
    if MOUNTAIN_TOP <= y <= MOUNTAIN_BOTTOM:
        density = _mountain_density(x, y)
    if 110 <= y <= 210 and 350 <= x <= 455:
        enso = _enso_density(x, y)
        if enso > density:
            density = enso
    return density


def _get_wash_layers() -> tuple[Image.Image, Image.Image]:
    """构建并缓存（2× 平滑水墨预览底层, 480×720 点阵墨色底层）。"""
    cached_preview = _wash_cache.get("preview2x")
    cached_plate = _wash_cache.get("plate")
    if isinstance(cached_preview, Image.Image) and isinstance(cached_plate, Image.Image):
        return cached_preview, cached_plate

    width, height = DESIGN_WIDTH, DESIGN_HEIGHT
    paper = PAPER_RGB
    ink = INK_RGB
    preview_bytes = bytearray(width * height * 3)
    plate_bytes = bytearray([WHITE_INDEX]) * (width * height)

    for y in range(height):
        row_offset = y * width
        for x in range(width):
            density = _wash_density(x, y)
            p = row_offset + x
            if density <= 0.001:
                o = p * 3
                preview_bytes[o] = paper[0]
                preview_bytes[o + 1] = paper[1]
                preview_bytes[o + 2] = paper[2]
                continue
            # 平滑预览：按密度做淡墨渲染（灰阶/暖灰过渡）
            alpha = min(0.62, density * 0.72)
            o = p * 3
            preview_bytes[o] = round(paper[0] * (1 - alpha) + ink[0] * alpha)
            preview_bytes[o + 1] = round(paper[1] * (1 - alpha) + ink[1] * alpha)
            preview_bytes[o + 2] = round(paper[2] * (1 - alpha) + ink[2] * alpha)
            # 点阵：8×8 有序点阵，疏密表现浓淡（不做随机噪点）
            threshold = (_BAYER8[y & 7][x & 7] + 0.5) / 64.0
            if density > threshold:
                plate_bytes[p] = INK_INDEX

    preview_small = Image.frombytes("RGB", (width, height), bytes(preview_bytes))
    preview_2x = preview_small.resize(
        (CANVAS_WIDTH, CANVAS_HEIGHT), Image.Resampling.BICUBIC
    )
    plate = Image.frombytes("P", (width, height), bytes(plate_bytes))
    plate.putpalette(_palette_bytes())
    _wash_cache["preview2x"] = preview_2x
    _wash_cache["plate"] = plate
    return preview_2x, plate


def _letter_wash_density(x: float, y: float) -> float:
    """大字信笺的极淡角落远山：只在底部边缘，不占正文区域。"""
    if y < 698:
        return 0.0
    ridge = (
        708
        - 4 * math.exp(-(((x - 60) / 60) ** 2))
        - 4 * math.exp(-(((x - 425) / 55) ** 2))
        + 0.7 * math.sin(x / 22)
    )
    if y < ridge:
        return 0.0
    fade = max(0.0, 1.0 - (y - ridge) / 14.0)
    if fade <= 0:
        return 0.0
    return 0.18 * (0.55 + 0.45 * fade) * fade


def _get_letter_wash_layers() -> tuple[Image.Image, Image.Image]:
    """构建并缓存大字信笺的极淡背景层（预览 2× 与点阵底图）。"""
    cached_preview = _letter_wash_cache.get("preview2x")
    cached_plate = _letter_wash_cache.get("plate")
    if isinstance(cached_preview, Image.Image) and isinstance(cached_plate, Image.Image):
        return cached_preview, cached_plate

    width, height = DESIGN_WIDTH, DESIGN_HEIGHT
    paper = PAPER_RGB
    ink = INK_RGB
    preview_bytes = bytearray(bytes(paper) * width * height)
    plate_bytes = bytearray([WHITE_INDEX]) * (width * height)
    for y in range(698, height):
        row_offset = y * width
        for x in range(width):
            density = _letter_wash_density(x, y)
            if density <= 0.001:
                continue
            p = row_offset + x
            alpha = min(0.30, density * 0.72)
            o = p * 3
            preview_bytes[o] = round(paper[0] * (1 - alpha) + ink[0] * alpha)
            preview_bytes[o + 1] = round(paper[1] * (1 - alpha) + ink[1] * alpha)
            preview_bytes[o + 2] = round(paper[2] * (1 - alpha) + ink[2] * alpha)
            threshold = (_BAYER8[y & 7][x & 7] + 0.5) / 64.0
            if density > threshold:
                plate_bytes[p] = INK_INDEX

    preview_small = Image.frombytes("RGB", (width, height), bytes(preview_bytes))
    preview_2x = preview_small.resize(
        (CANVAS_WIDTH, CANVAS_HEIGHT), Image.Resampling.BICUBIC
    )
    plate = Image.frombytes("P", (width, height), bytes(plate_bytes))
    plate.putpalette(_palette_bytes())
    _letter_wash_cache["preview2x"] = preview_2x
    _letter_wash_cache["plate"] = plate
    return preview_2x, plate


# ---------------------------------------------------------------------------
# 清晰元素（文字、印章、竹叶、水纹）：2× 绘制后缩放
# ---------------------------------------------------------------------------
def _draw_seal(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    size: float,
    char: str,
) -> None:
    """在超采样坐标上画一枚朱红小印（白文：红底白字）。"""
    half = size / 2
    radius = max(1.5, size * 0.08)
    draw.rounded_rectangle(
        [cx - half, cy - half, cx + half, cy + half],
        radius=radius,
        fill=RED_RGB,
    )
    char_size = max(8, int(round(size * 0.64 / SUPERSAMPLE)))
    font = get_font(char_size, "seal")
    draw.text((cx, cy + size * 0.01), char, font=font, fill=PAPER_RGB, anchor="mm")


def _draw_header(draw: ImageDraw.ImageDraw, label: str) -> None:
    label_text = f"来自 · {label}"
    seal_size = HEADER_SEAL_SIZE * SUPERSAMPLE
    gap = 9 * SUPERSAMPLE
    max_width = (DESIGN_WIDTH - 72) * SUPERSAMPLE
    chosen_font = get_font(HEADER_FONT_SIZES[-1], "header")
    text_width = 0.0
    for size in HEADER_FONT_SIZES:
        font = get_font(size, "header")
        text_width = font.getlength(label_text)
        chosen_font = font
        if seal_size + gap + text_width <= max_width:
            break

    total = seal_size + gap + text_width
    start_x = (DESIGN_WIDTH * SUPERSAMPLE - total) / 2
    center_y = HEADER_CENTER_Y * SUPERSAMPLE
    _draw_seal(
        draw,
        start_x + seal_size / 2,
        center_y,
        seal_size,
        HEADER_SEAL_CHAR,
    )
    draw.text(
        (start_x + seal_size + gap, center_y),
        label_text,
        font=chosen_font,
        fill=INK_RGB,
        anchor="lm",
    )


def _draw_body(draw: ImageDraw.ImageDraw, layout: BodyLayout) -> None:
    line_height_s = layout.line_height * SUPERSAMPLE
    total_height_s = layout.total_height * SUPERSAMPLE
    start_y = BODY_CENTER_Y * SUPERSAMPLE - total_height_s / 2
    center_x = DESIGN_WIDTH * SUPERSAMPLE / 2
    for i, line in enumerate(layout.lines):
        if not line:
            continue
        y = start_y + i * line_height_s + line_height_s / 2
        draw.text(
            (center_x, y),
            line.rstrip(),
            font=layout.font,
            fill=INK_RGB,
            anchor="mm",
        )


def _draw_footer(draw: ImageDraw.ImageDraw, char: str = FOOTER_SEAL_CHAR, size: float = FOOTER_SEAL_SIZE) -> None:
    font = get_font(FOOTER_FONT_SIZE, "footer")
    footer_text = "来自爱的信 · letters-from-love"
    text_width = font.getlength(footer_text)
    gap = 7 * SUPERSAMPLE
    seal_size = size * SUPERSAMPLE
    total = text_width + gap + seal_size
    start_x = (DESIGN_WIDTH * SUPERSAMPLE - total) / 2
    center_y = FOOTER_CENTER_Y * SUPERSAMPLE
    draw.text(
        (start_x, center_y),
        footer_text,
        font=font,
        fill=INK_RGB,
        anchor="lm",
    )
    _draw_seal(
        draw,
        start_x + text_width + gap + seal_size / 2,
        center_y,
        seal_size,
        char,
    )


def _quadratic_points(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    steps: int = 24,
) -> list[tuple[float, float]]:
    points = []
    for i in range(steps + 1):
        t = i / steps
        mt = 1 - t
        x = mt * mt * p0[0] + 2 * mt * t * p1[0] + t * t * p2[0]
        y = mt * mt * p0[1] + 2 * mt * t * p1[1] + t * t * p2[1]
        points.append((x, y))
    return points


def _draw_curve(
    draw: ImageDraw.ImageDraw,
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    width: float,
    color: tuple[int, int, int],
) -> None:
    pts = [(x * SUPERSAMPLE, y * SUPERSAMPLE) for x, y in _quadratic_points(p0, p1, p2)]
    w = max(1, round(width * SUPERSAMPLE))
    draw.line(pts, fill=color, width=w, joint="curve")
    r = w / 2
    for px, py in (pts[0], pts[-1]):
        draw.ellipse([px - r, py - r, px + r, py + r], fill=color)


def _leaf_polygon(
    base: tuple[float, float], length: float, width: float, angle_deg: float
) -> list[tuple[float, float]]:
    """生成一片竹叶的柳叶形多边形（设计坐标）。"""
    angle = math.radians(angle_deg)
    ca, sa = math.cos(angle), math.sin(angle)
    points: list[tuple[float, float]] = []
    steps = 12
    for i in range(steps + 1):
        t = i / steps
        xx = t * length
        yy = -width * math.sin(math.pi * t)
        points.append((base[0] + xx * ca - yy * sa, base[1] + xx * sa + yy * ca))
    for i in range(steps - 1, 0, -1):
        t = i / steps
        xx = t * length
        yy = width * 0.72 * math.sin(math.pi * t)
        points.append((base[0] + xx * ca - yy * sa, base[1] + xx * sa + yy * ca))
    return points


def _draw_bamboo(draw: ImageDraw.ImageDraw) -> None:
    """左下角几笔水墨竹叶：墨黑枝干 + 少量墨绿叶片。"""
    # 枝干
    _draw_curve(draw, (30, 650), (48, 616), (74, 592), 2.2, INK_RGB)
    _draw_curve(draw, (58, 616), (80, 610), (100, 594), 1.5, INK_RGB)
    _draw_curve(draw, (40, 634), (54, 630), (66, 622), 1.2, INK_RGB)

    leaves = (
        # (base, length, width, angle, color)
        ((72, 594), 28, 5.2, -42, INK_RGB),
        ((76, 594), 26, 4.8, -4, GREEN_RGB),
        ((98, 595), 23, 4.4, -18, GREEN_RGB),
        ((58, 616), 30, 5.2, -72, INK_RGB),
        ((64, 618), 25, 4.6, 24, GREEN_RGB),
        ((40, 636), 23, 4.2, -128, INK_RGB),
        ((50, 628), 20, 3.8, 162, GREEN_RGB),
        ((34, 646), 19, 3.6, 38, GREEN_RGB),
    )
    for base, length, width, angle, color in leaves:
        poly = [
            (x * SUPERSAMPLE, y * SUPERSAMPLE)
            for x, y in _leaf_polygon(base, length, width, angle)
        ]
        draw.polygon(poly, fill=color)
        # 叶脉一笔（略深/略同色的细线）
        rad = math.radians(angle)
        tip = (
            (base[0] + length * 0.86 * math.cos(rad)) * SUPERSAMPLE,
            (base[1] + length * 0.86 * math.sin(rad)) * SUPERSAMPLE,
        )
        base_s = (base[0] * SUPERSAMPLE, base[1] * SUPERSAMPLE)
        draw.line([base_s, tip], fill=color, width=max(1, round(0.7 * SUPERSAMPLE)))


def _draw_water_ripples(draw: ImageDraw.ImageDraw) -> None:
    """底部几笔淡青/墨色水纹（虚线笔触，克制）。"""
    ripples = (
        # (y, x_start, x_end, amplitude, period, dash, gap, color, width)
        (643, 128, 312, 1.6, 26, 13, 6, BLUE_RGB, 1.4),
        (649, 76, 232, 1.3, 22, 11, 6, INK_RGB, 1.2),
        (651, 252, 404, 1.4, 24, 12, 6, BLUE_RGB, 1.4),
        (655, 168, 290, 1.0, 20, 9, 7, INK_RGB, 1.1),
    )
    for y0, xs, xe, amp, period, dash, gap, color, width in ripples:
        x = float(xs)
        while x < xe:
            seg_end = min(x + dash, float(xe))
            pts = []
            sample = x
            while sample <= seg_end:
                yy = y0 + amp * math.sin((sample - xs) / period * 2 * math.pi)
                pts.append((sample * SUPERSAMPLE, yy * SUPERSAMPLE))
                sample += 1.5
            if len(pts) >= 2:
                draw.line(
                    pts,
                    fill=color,
                    width=max(1, round(width * SUPERSAMPLE)),
                    joint="curve",
                )
            x += dash + gap


def _draw_crisp(draw: ImageDraw.ImageDraw, label: str, layout: BodyLayout) -> None:
    _draw_header(draw, label)
    _draw_body(draw, layout)
    _draw_footer(draw)
    _draw_bamboo(draw)
    _draw_water_ripples(draw)


def _layout_title(
    title: str, max_width: float
) -> tuple[list[str], ImageFont.FreeTypeFont, int]:
    """让标题在一页顶部最多排两行（过长时缩小字号或截断加省略号）。"""
    if not title:
        return [], get_font(LONG_TITLE_MIN_SIZE, "header"), LONG_TITLE_MIN_SIZE

    def greedy(font: ImageFont.FreeTypeFont) -> list[str]:
        lines: list[str] = []
        current = ""
        for ch in title:
            if current and font.getlength(current + ch) > max_width + 0.5:
                lines.append(current.rstrip())
                current = ch.lstrip()
            else:
                current += ch
        if current.strip():
            lines.append(current.strip())
        return lines

    for size in range(LONG_TITLE_MAX_SIZE, LONG_TITLE_MIN_SIZE - 1, -1):
        font = get_font(size, "header")
        lines = greedy(font)
        if lines and len(lines) <= 2:
            return lines, font, size

    size = LONG_TITLE_MIN_SIZE
    font = get_font(size, "header")
    lines = greedy(font)
    if len(lines) > 2:
        lines = lines[:2]
        while lines[1] and font.getlength(lines[1] + "…") > max_width + 0.5:
            lines[1] = lines[1][:-1]
        lines[1] += "…"
    return lines, font, size


def _draw_long_header(
    draw: ImageDraw.ImageDraw, label: str, title: str, is_first_page: bool
) -> None:
    """长信页眉：小号落款印「信」+ 来自 · label；第一页在顶部显示标题。"""
    label_text = f"来自 · {label}"
    seal_size = LONG_HEADER_SEAL_SIZE * SUPERSAMPLE
    gap = 7 * SUPERSAMPLE
    max_width = (DESIGN_WIDTH - 80) * SUPERSAMPLE
    chosen_font = get_font(LONG_HEADER_FROM_FONT_SIZE, "header")
    text_width = chosen_font.getlength(label_text)
    for size in range(LONG_HEADER_FROM_FONT_SIZE, 10, -1):
        font = get_font(size, "header")
        width = font.getlength(label_text)
        chosen_font = font
        text_width = width
        if seal_size + gap + text_width <= max_width:
            break

    total = seal_size + gap + text_width
    start_x = (DESIGN_WIDTH * SUPERSAMPLE - total) / 2
    center_y = LONG_HEADER_FROM_Y * SUPERSAMPLE
    _draw_seal(draw, start_x + seal_size / 2, center_y, seal_size, HEADER_SEAL_CHAR)
    draw.text(
        (start_x + seal_size + gap, center_y),
        label_text,
        font=chosen_font,
        fill=INK_RGB,
        anchor="lm",
    )

    if is_first_page and title:
        lines, title_font, title_size = _layout_title(
            title, LONG_BODY_MAX_WIDTH * SUPERSAMPLE
        )
        y = LONG_TITLE_Y * SUPERSAMPLE
        center_x = DESIGN_WIDTH * SUPERSAMPLE / 2
        line_step = round(title_size * 1.15) * SUPERSAMPLE
        for line in lines:
            draw.text(
                (center_x, y),
                line,
                font=title_font,
                fill=INK_RGB,
                anchor="mm",
            )
            y += line_step


def _draw_long_body(draw: ImageDraw.ImageDraw, layout: LongPageLayout) -> None:
    font = get_font(layout.font_size, "body")
    line_height_s = layout.line_height * SUPERSAMPLE
    gap_s = LONG_PARAGRAPH_GAP * SUPERSAMPLE
    transitions = sum(
        1
        for idx in range(1, len(layout.lines))
        if layout.new_paragraph[idx]
    )
    total_s = len(layout.lines) * line_height_s + transitions * gap_s
    y = (
        LONG_BODY_TOP * SUPERSAMPLE
        + (LONG_BODY_MAX_HEIGHT * SUPERSAMPLE - total_s) / 2
        + line_height_s / 2
    )
    center_x = DESIGN_WIDTH * SUPERSAMPLE / 2
    for index, line in enumerate(layout.lines):
        if index > 0 and layout.new_paragraph[index]:
            y += gap_s
        if line:
            draw.text(
                (center_x, y),
                line,
                font=font,
                fill=INK_RGB,
                anchor="mm",
            )
        y += line_height_s


def _draw_long_footer(
    draw: ImageDraw.ImageDraw, page_no: int, page_count: int
) -> None:
    """长信页脚：左侧「来自爱的信 · letters-from-love」+ 小印，右侧清晰页码 1/N。"""
    font = get_font(LONG_FOOTER_TEXT_SIZE, "footer")
    footer_text = "来自爱的信 · letters-from-love"
    center_y = LONG_FOOTER_CENTER_Y * SUPERSAMPLE
    left = LONG_FOOTER_MARGIN_X * SUPERSAMPLE
    text_width = font.getlength(footer_text)
    draw.text((left, center_y), footer_text, font=font, fill=INK_RGB, anchor="lm")

    seal_size = 14 * SUPERSAMPLE
    gap = 6 * SUPERSAMPLE
    _draw_seal(
        draw,
        left + text_width + gap + seal_size / 2,
        center_y,
        seal_size,
        FOOTER_SEAL_CHAR,
    )

    page_font = get_font(LONG_FOOTER_PAGE_SIZE, "seal")
    right = (DESIGN_WIDTH - LONG_FOOTER_MARGIN_X) * SUPERSAMPLE
    draw.text(
        (right, center_y),
        f"{page_no}/{page_count}",
        font=page_font,
        fill=INK_RGB,
        anchor="rm",
    )


def _draw_letter_decorations(draw: ImageDraw.ImageDraw) -> None:
    """大字信笺的角落小装饰：底部两角极小竹叶 + 淡青水纹，不占正文区。"""
    _draw_curve(draw, (26, 719), (34, 712), (43, 704), 1.2, INK_RGB)
    _draw_curve(draw, (34, 714), (43, 713), (52, 709), 0.9, INK_RGB)
    tiny_leaves = (
        ((40, 705), 11, 2.2, -42, INK_RGB),
        ((41, 704), 10, 2.0, -6, GREEN_RGB),
        ((50, 709), 9, 1.8, -18, GREEN_RGB),
        ((34, 714), 10, 2.0, -72, INK_RGB),
        ((36, 715), 9, 1.8, 22, GREEN_RGB),
    )
    for base, length, width, angle, color in tiny_leaves:
        poly = [
            (x * SUPERSAMPLE, y * SUPERSAMPLE)
            for x, y in _leaf_polygon(base, length, width, angle)
        ]
        draw.polygon(poly, fill=color)

    tiny_ripples = (
        (711, 122, 250, 0.8, 20, 11, 8, BLUE_RGB, 0.9),
        (715, 70, 190, 0.7, 18, 9, 8, INK_RGB, 0.8),
        (716, 236, 350, 0.7, 18, 9, 8, BLUE_RGB, 0.9),
    )
    for y0, xs, xe, amp, period, dash, gap, color, width in tiny_ripples:
        x = float(xs)
        while x < xe:
            seg_end = min(x + dash, float(xe))
            pts = []
            sample = x
            while sample <= seg_end:
                yy = y0 + amp * math.sin((sample - xs) / period * 2 * math.pi)
                pts.append((sample * SUPERSAMPLE, yy * SUPERSAMPLE))
                sample += 1.5
            if len(pts) >= 2:
                draw.line(
                    pts,
                    fill=color,
                    width=max(1, round(width * SUPERSAMPLE)),
                    joint="curve",
                )
            x += dash + gap


def _draw_long_crisp(
    draw: ImageDraw.ImageDraw,
    label: str,
    title: str,
    layout: LongPageLayout,
) -> None:
    _draw_long_header(draw, label, title, layout.page_no == 1)
    _draw_long_body(draw, layout)
    _draw_long_footer(draw, layout.page_no, layout.page_count)
    _draw_letter_decorations(draw)


# ---------------------------------------------------------------------------
# 平滑图 → 6 色索引
# ---------------------------------------------------------------------------
def _map_rgb_to_index(r: int, g: int, b: int) -> int:
    """把平滑 RGB 映射到合法 6 色索引：按纸白到各墨色的混合线段找最近色。"""
    key = (r << 16) | (g << 8) | b
    cached = _rgb_index_cache.get(key)
    if cached is not None:
        return cached

    wr, wg, wb = PAPER_RGB
    if r == wr and g == wg and b == wb:
        _rgb_index_cache[key] = WHITE_INDEX
        return WHITE_INDEX

    best_index = WHITE_INDEX
    best_residual = float("inf")
    best_t = 0.0
    for index in (0, 2, 3, 5, 6):
        cr, cg, cb = PALETTE_RGB[index]
        dr, dg, db = cr - wr, cg - wg, cb - wb
        denom = dr * dr + dg * dg + db * db
        t = ((r - wr) * dr + (g - wg) * dg + (b - wb) * db) / denom
        if t < 0.0:
            t = 0.0
        elif t >= 1.0:
            t = 1.0
        pr = wr + t * dr
        pg = wg + t * dg
        pb = wb + t * db
        residual = (r - pr) ** 2 + (g - pg) ** 2 + (b - pb) ** 2
        if residual < best_residual - 1e-9:
            best_residual = residual
            best_index = index
            best_t = t

    result = best_index if best_t >= COVERAGE_THRESHOLD else WHITE_INDEX
    _rgb_index_cache[key] = result
    return result


def quantize_image(image: Image.Image) -> Image.Image:
    """把 480×720 图像映射成 P 模式 6 色索引图（索引均在合法集合内）。"""
    if image.size != (DESIGN_WIDTH, DESIGN_HEIGHT):
        raise RenderError(
            f"设计画布应为 {DESIGN_WIDTH}×{DESIGN_HEIGHT}，实际为 {image.size[0]}×{image.size[1]}。"
        )
    if image.mode == "P":
        pixels = image.tobytes()
        invalid = set(pixels) - VALID_INDICES
        if invalid:
            raise RenderError(f"P 模式索引图里出现了非法的颜色索引：{sorted(invalid)}")
        return image
    rgb = image.convert("RGB")
    raw = rgb.tobytes()
    out = bytearray(DESIGN_WIDTH * DESIGN_HEIGHT)
    cache = _rgb_index_cache
    for p in range(len(out)):
        offset = p * 3
        key = (raw[offset] << 16) | (raw[offset + 1] << 8) | raw[offset + 2]
        value = cache.get(key)
        if value is None:
            value = _map_rgb_to_index(raw[offset], raw[offset + 1], raw[offset + 2])
        out[p] = value
    indexed = Image.frombytes("P", (DESIGN_WIDTH, DESIGN_HEIGHT), bytes(out))
    indexed.putpalette(_palette_bytes())
    return indexed


# ---------------------------------------------------------------------------
# 版式渲染：预览（平滑灰阶水墨）与点阵（6 色索引）
# ---------------------------------------------------------------------------
def _compose_layers_from_draw(
    draw_fn,
    *,
    include_preview: bool,
    wash_layers: tuple[Image.Image, Image.Image] | None = None,
) -> tuple[Image.Image, Image.Image | None]:
    """把清晰元素绘制函数合成到水墨底层上，返回 (点阵图, 预览图或 None)。"""
    if wash_layers is None:
        wash_preview_2x, wash_plate = _get_wash_layers()
    else:
        wash_preview_2x, wash_plate = wash_layers

    # 平滑预览：以 2× 淡墨底层为底，叠加清晰文字/印章/竹叶/水纹，再 LANCZOS 缩小
    preview = None
    if include_preview:
        preview_canvas = wash_preview_2x.copy()
        draw_fn(ImageDraw.Draw(preview_canvas))
        preview = preview_canvas.resize(
            (DESIGN_WIDTH, DESIGN_HEIGHT), Image.Resampling.LANCZOS
        )

    # 点阵：远山/云气/圆相用有序点阵底层，清晰元素按最近色阈值叠上去
    crisp_canvas = Image.new("RGB", (CANVAS_WIDTH, CANVAS_HEIGHT), PAPER_RGB)
    draw_fn(ImageDraw.Draw(crisp_canvas))
    crisp_small = crisp_canvas.resize(
        (DESIGN_WIDTH, DESIGN_HEIGHT), Image.Resampling.LANCZOS
    )
    crisp_indexed = quantize_image(crisp_small)

    plate_bytes = bytearray(wash_plate.tobytes())
    crisp_bytes = crisp_indexed.tobytes()
    for i, value in enumerate(crisp_bytes):
        if value != WHITE_INDEX:
            plate_bytes[i] = value
    plate = Image.frombytes("P", (DESIGN_WIDTH, DESIGN_HEIGHT), bytes(plate_bytes))
    plate.putpalette(_palette_bytes())
    return plate, preview


def _render_layers(
    text: object, from_label: object = "宝贝"
) -> tuple[Image.Image, Image.Image]:
    """返回 (480×720 设计方向 P 模式点阵图, 480×720 平滑 RGB 预览图)。"""
    cleaned = validate_text(text)
    label = normalize_label(from_label)
    layout = _plan_body(cleaned)
    plate, preview = _compose_layers_from_draw(
        lambda draw: _draw_crisp(draw, label, layout), include_preview=True
    )
    assert preview is not None
    return plate, preview


def render_plate(text: object, from_label: object = "宝贝") -> Image.Image:
    """渲染 480×720 设计方向的 6 色索引图（供检查配色/点阵用）。"""
    plate, _preview = _render_layers(text, from_label)
    return plate


def _render_art(text: object, from_label: object = "宝贝") -> tuple[bytes, Image.Image]:
    plate, preview = _render_layers(text, from_label)
    frame = image_to_frame(plate)
    return frame, preview


def render_image(text: object, from_label: object = "宝贝") -> Image.Image:
    """渲染 480×720 的平滑 RGB 预览图（水墨灰阶 + 2× 超采样 LANCZOS）。"""
    _frame, preview = _render_art(text, from_label)
    return preview


# ---------------------------------------------------------------------------
# 旋转 / 打包 / 校验
# ---------------------------------------------------------------------------
def _parse_bool(value: object) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "on", "y")


def output_settings() -> dict:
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
    if image.size != (DESIGN_WIDTH, DESIGN_HEIGHT):
        raise RenderError(
            f"设计画布应为 {DESIGN_WIDTH}×{DESIGN_HEIGHT}，实际为 {image.size[0]}×{image.size[1]}。"
        )
    if rotation == 90:
        buffer = image.transpose(Image.Transpose.ROTATE_270)
    elif rotation == 270:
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
    """把设计图（P 模式索引图或平滑 RGB 图）转成 172800 字节的 4-bit 六色帧。"""
    settings = output_settings()
    rotation = settings["rotation"] if rotation is None else rotation
    flip_x = settings["flip_x"] if flip_x is None else flip_x
    flip_y = settings["flip_y"] if flip_y is None else flip_y
    nibble_order = settings["nibble_order"] if nibble_order is None else nibble_order

    indexed = quantize_image(image)
    buffer = rotate_for_buffer(indexed, rotation)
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
    """渲染一条来信，返回 (172800 字节帧, 480×720 平滑 RGB 预览图)。"""
    return _render_art(text, from_label)


def render_pages(
    text: object,
    from_label: object = "宝贝",
    title: object = "",
    *,
    previews: bool = False,
) -> list[RenderedPage]:
    """把来信渲染成一页或多页大字信笺，每页返回 172800 字节 6 色帧。

    一页能放下的信自动放大字号（30–48px）；超过一页的按 32px 大字均衡分页。
    默认不生成平滑预览图以加快批量导入；需要样张时传 previews=True。
    """
    cleaned = validate_long_text(text)
    label = normalize_label(from_label)
    clean_title = normalize_title(title)
    layouts = layout_long_pages(cleaned, label, clean_title)
    letter_wash = _get_letter_wash_layers()
    pages: list[RenderedPage] = []
    for layout in layouts:
        plate, preview = _compose_layers_from_draw(
            lambda draw, layout=layout: _draw_long_crisp(
                draw, label, clean_title, layout
            ),
            include_preview=previews,
            wash_layers=letter_wash,
        )
        frame = image_to_frame(plate)
        pages.append(
            RenderedPage(
                frame=frame,
                image=preview,
                page_no=layout.page_no,
                page_count=layout.page_count,
                text=layout.text,
                lines=list(layout.lines),
                char_count=layout.char_count,
                font_size=layout.font_size,
                line_height=layout.line_height,
            )
        )
    return pages


def save_preview(image: Image.Image, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    image.convert("RGB").save(str(path), format="PNG", optimize=True)


def save_buffer_preview(image: Image.Image, path: Path) -> None:
    settings = output_settings()
    buffer = rotate_for_buffer(image.convert("RGB"), settings["rotation"])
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
            ("记得喝水，今天也要好好吃饭。", "宝贝", 2),
            ("不要太努力了，工资都还没有发呢", "宝贝", 2),
            ("今天也要开心，不用当最厉害的人。", "女儿", 2),
            ("改变永远都不晚", "自己", 1),
            ("你攒的是选择权，不是焦虑。", "漂流瓶", 2),
            ("有些话，正在路上。", "爱你的人", 2),
        ]
        for text, label, expected_lines in samples:
            layout = layout_body(text)
            if len(layout["lines"]) != expected_lines:
                raise RenderError(f"排版行数不符合预期：{text!r} -> {layout['lines']}")
            frame, image = render_message(text, label)
            stats = validate_frame(frame)
            assert image.size == (DESIGN_WIDTH, DESIGN_HEIGHT)
            counts = stats["index_counts"]
            if counts[0] == 0:
                raise RenderError(f"样例「{text}」没有渲染出墨字。")
            if counts[3] == 0:
                raise RenderError(f"样例「{text}」没有朱红印章。")
            if counts[6] == 0 or counts[5] == 0:
                raise RenderError(f"样例「{text}」缺少竹叶墨绿或水纹淡青。")
            if counts[2] != 0:
                raise RenderError(f"样例「{text}」出现了未预期的黄色。")

        checks = {
            "记得喝水，今天也要好好吃饭。": ["记得喝水，", "今天也要好好吃饭。"],
            "不要太努力了，工资都还没有发呢": ["不要太努力了，", "工资都还没有发呢"],
            "今天也要开心，不用当最厉害的人。": ["今天也要开心，", "不用当最厉害的人。"],
            "改变永远都不晚": ["改变永远都不晚"],
        }
        for text, expected in checks.items():
            got = layout_body(text)["lines"]
            if got != expected:
                raise RenderError(f"断行不符合预期：{text!r} -> {got}，期望 {expected}")

        long_text = "今天天气真好呀我们一起去公园好好吃饭散步聊天晒太阳看云朵"
        long_layout = layout_body(long_text)
        if len(long_layout["lines"]) > 4:
            raise RenderError(f"长句行数过多：{long_layout['lines']}")
        if "".join(long_layout["lines"]) != long_text:
            raise RenderError("长句排版后文字丢失或被改写")
        for line in long_layout["lines"]:
            if len(line) <= 1:
                raise RenderError(f"出现孤字行：{long_layout['lines']}")
            if line[0] in CLOSING_PUNCT:
                raise RenderError(f"出现行首标点：{long_layout['lines']}")
        if not any("好好吃饭" in line for line in long_layout["lines"]):
            raise RenderError(f"常用短语被拆开了：{long_layout['lines']}")

        for text in ("好", "爱" * MAX_TEXT_CHARS, "第一行\n第二行", "  前后空格  "):
            frame, image = render_message(text, "宝贝")
            validate_frame(frame)
            if image.mode != "RGB":
                raise RenderError("预览图应为平滑 RGB 图")
            if len(layout_body(text)["lines"]) > BODY_MAX_LINES:
                raise RenderError(f"排版行数超过上限：{text!r}")
        sixty = layout_body("爱" * MAX_TEXT_CHARS)
        line_lengths = [len(line) for line in sixty["lines"]]
        if max(line_lengths) - min(line_lengths) > 1:
            raise RenderError(f"60 字排版不够均衡：{line_lengths}")

        for bad in ("", "   \n\t ", "爱" * (MAX_TEXT_CHARS + 1)):
            try:
                render_message(bad, "宝贝")
            except RenderError:
                pass
            else:
                raise RenderError(f"非法正文未被拦截：{bad!r}")

        _frame, image = render_message("方向测试", "宝贝")
        frame_90 = image_to_frame(image, rotation=90, nibble_order="high_first")
        frame_270 = image_to_frame(image, rotation=270, nibble_order="high_first")
        validate_frame(frame_90)
        validate_frame(frame_270)
        if frame_90 == frame_270:
            raise RenderError("90° 与 270° 旋转结果不应完全相同")
        frame_low = image_to_frame(image, rotation=90, nibble_order="low_first")
        validate_frame(frame_low)
        if frame_to_pixels(frame_low, "low_first") != frame_to_pixels(frame_90, "high_first"):
            raise RenderError("low_first 打包/解包与 high_first 不一致")
        if validate_frame(frame_low)["bytes"] != 172800:
            raise RenderError("low_first 帧长度不对")

        try:
            image_to_frame(image, rotation=45)
        except RenderError:
            pass
        else:
            raise RenderError("非法旋转角度未被拦截")

        short_letter = render_pages("记得喝水，今天也要好好吃饭。", "宝贝", "一页信笺")
        if len(short_letter) != 1 or short_letter[0].font_size < 40:
            raise RenderError(
                f"短文单页大字号异常：{[(p.page_count, p.font_size) for p in short_letter]}"
            )
        validate_frame(short_letter[0].frame)
        base_sentence = "今天也要好好吃饭，记得早点睡觉，周末一起去公园散步。"
        weather = "天气好的时候，可以看看窗外的树和天上的云。"
        max_one_page_text = (base_sentence + weather * 10)[:ONE_PAGE_MAX_CHARS]
        max_one_page = render_pages(max_one_page_text, "爸爸", "一页信笺")
        if len(max_one_page) != 1 or not (
            LETTER_MIN_FONT_SIZE <= max_one_page[0].font_size <= LETTER_BASE_FONT_SIZE + 2
        ):
            raise RenderError(
                f"一页上限排版异常：{len(max_one_page)} 页，"
                f"字号 {[p.font_size for p in max_one_page]}"
            )
        validate_frame(max_one_page[0].frame)
        split_letter = render_pages(max_one_page_text + max_one_page_text, "爸爸", "长信")
        if len(split_letter) < 2 or any(
            p.font_size != LETTER_BASE_FONT_SIZE for p in split_letter
        ):
            raise RenderError(
                f"超一页分页字号异常：{[(p.page_count, p.font_size) for p in split_letter]}"
            )
        for page in split_letter:
            validate_frame(page.frame)

        frame, _ = render_message("记得喝水", "宝贝")
        stats = validate_frame(frame)
        fonts = font_info()
        print(
            "render.py 自检通过："
            f"{stats['bytes']} 字节，{stats['pixels']} 像素，"
            f"颜色计数 {stats['index_counts']}；正文字体 {fonts['body']}"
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
    parser.add_argument("--out-png", type=Path, help="输出 480×720 平滑预览 PNG 路径")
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
