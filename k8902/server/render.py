#!/usr/bin/env python3
"""把一条「来自爱的信」渲染成合宙 K8902 电子工牌需要的 6 色 4-bit 索引点阵。

硬件事实（来自 openLuat/LuatOS `module/Air8902/factory` @ master）：
- 屏幕：JD7601，物理 480×720 竖屏，六色墨水屏，LuatOS Lua 5.3。
- 逻辑点阵缓冲区：720×480（stride 360 字节），`panel:drawIndex4(0, 0, 720, 480, bin)`。
- 帧大小：720×480/2 = 172800 字节，两像素/字节。
- 颜色索引：0 黑、1 白、2 黄、3 红、5 蓝、6 绿（0x4 非法）。

版式与预览：
- 设计画布 480×720，先在 960×1440 的 2× 画布上用 RGB 绘制文字与装饰，
  再用 LANCZOS 缩回 480×720，得到平滑的预览 PNG；
- 正文默认使用 Noto Serif CJK SC（Medium → Regular，可用 LOVE_FONT 覆盖），
  页眉/页脚用 Noto Sans CJK（Medium/Regular，可用 LOVE_UI_FONT 覆盖）；
- 中文按标点切句并均衡排成 1–3 行（长句再按行宽均衡拆分），
  避免行首标点、孤字成行和把「好好吃饭」这类短语硬拆到两行；
- 输出 .bin 时把平滑图按调色板混合线段做最近颜色映射，只产生合法 6 色索引，
  不做抖动，避免噪点。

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
# ROTATION：顺时针旋转角度，把 480×720 竖屏设计图转成 720×480 缓冲区。
# 只支持 90 或 270；真机若显示方向不对，把 90 改成 270 试试。
ROTATION = 90
# 若旋转后仍出现镜像/倒置，可再打开 FLIP_X / FLIP_Y 微调。
FLIP_X = False
FLIP_Y = False
# 每字节内两个像素的写入顺序："high_first"（高半字节是左边像素）或 "low_first"。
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
# 0x4 是保留/非法索引，绝不能出现在输出里。

# 屏幕六色在预览中的近似 RGB（真机颜色由面板决定）。
PALETTE_RGB = {
    0: (30, 28, 26),     # 黑
    1: (250, 247, 240),  # 白（微暖纸白）
    2: (229, 182, 54),   # 黄
    3: (197, 62, 54),    # 红
    5: (66, 106, 160),   # 蓝（克制备用）
    6: (70, 132, 94),    # 绿（克制备用）
}
# 兼容旧命名
PREVIEW_RGB = PALETTE_RGB
WHITE_INDEX = COLOR_INDEX["white"]
COVERAGE_THRESHOLD = 0.5

MAX_TEXT_CHARS = 60
MAX_LABEL_CHARS = 12

# ---------------------------------------------------------------------------
# 字体
# ---------------------------------------------------------------------------
DEFAULT_BODY_FONT = "/usr/share/fonts/opentype/noto/NotoSerifCJK-Medium.ttc"
BODY_FONT_CANDIDATES = (
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Medium.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-SemiBold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSerifCJK-Medium.ttc",
    "/usr/share/fonts/truetype/noto/NotoSerifCJK-Regular.ttc",
    # 找不到 Serif 时回退到现有 Sans 逻辑
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Medium.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
)
DEFAULT_UI_FONT = "/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc"
HEADER_FONT_CANDIDATES = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Medium.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
)
FOOTER_FONT_CANDIDATES = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Medium.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
)
UI_FONT_CANDIDATES = HEADER_FONT_CANDIDATES

# ---------------------------------------------------------------------------
# 版式参数（基于 480×720 竖屏画布，绘制时乘 SUPERSAMPLE）
# ---------------------------------------------------------------------------
HEADER_CENTER_Y = 78
ACCENT_CENTER_Y = 111
ACCENT_WIDTH = 40
ACCENT_HEIGHT = 3
FOOTER_CENTER_Y = 668
FOOTER_FONT_SIZE = 17
HEADER_FONT_SIZES = (24, 23, 22, 21, 20, 19, 18, 17, 16)

BODY_MARGIN_X = 50
BODY_MAX_WIDTH = DESIGN_WIDTH - 2 * BODY_MARGIN_X  # 380
BODY_TOP = 148
BODY_BOTTOM = 632
BODY_CENTER_Y = 386.0
BODY_MAX_HEIGHT = BODY_BOTTOM - BODY_TOP  # 484
BODY_MAX_LINES = 6
BODY_MAX_SIZE = 64
BODY_MIN_SIZE = 22
BODY_SIZE_STEP = 2
PUNCT_LAYOUT_MIN_SIZE = 32
LINE_HEIGHT_RATIO = 1.55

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
                f"请检查环境变量 {env_name}，或安装 Noto Serif/Sans CJK 字体。"
            )
        _resolved_font_path_cache[role] = path
        return path

    if role == "body":
        candidates = BODY_FONT_CANDIDATES
    elif role == "footer":
        candidates = FOOTER_FONT_CANDIDATES
    else:
        candidates = HEADER_FONT_CANDIDATES
    for candidate in candidates:
        path = Path(candidate)
        if path.is_file():
            _resolved_font_path_cache[role] = path
            return path

    if role != "body":
        # UI 字体缺失时退回正文衬线字体，保证仍能渲染
        try:
            return _resolve_font_path("body")
        except FontError:
            pass
        raise FontError(
            "找不到界面字体（Noto Sans CJK）。请安装 fonts-noto-cjk，"
            "或设置环境变量 LOVE_UI_FONT=/path/to/font.ttc。"
        )

    raise FontError(
        "找不到中文字体。请安装 fonts-noto-cjk"
        f"（默认优先 {DEFAULT_BODY_FONT}，缺失时回退 Noto Sans CJK），"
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
        if "SC" in tokens or "Simplified" in family:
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
    """返回当前正文/页眉/页脚实际使用的字体路径（供自检与排查）。"""
    return {
        "body": str(_resolve_font_path("body")),
        "header": str(_resolve_font_path("header")),
        "footer": str(_resolve_font_path("footer")),
    }


def _palette_bytes() -> list[int]:
    palette: list[int] = []
    for idx in range(256):
        palette.extend(PALETTE_RGB.get(idx, (255, 0, 255)))
    return palette


def _new_canvas() -> Image.Image:
    return Image.new("RGB", (CANVAS_WIDTH, CANVAS_HEIGHT), PALETTE_RGB[WHITE_INDEX])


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
    """按逗号/句号等标点切分为短句，标点和后续闭合引号归入前一句。"""
    clauses: list[str] = []
    start = 0
    i = 0
    n = len(paragraph)
    while i < n:
        ch = paragraph[i]
        is_break = ch in CLAUSE_BREAKS
        # 避免把 3.14 这样的数字拆开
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
        # 把标点后的空白留在上一句末尾，拼接同行时保留自然间隔
        k = j
        while k < n and paragraph[k].isspace():
            k += 1
        piece = paragraph[start:k].lstrip()
        if piece.strip():
            # 保留行内/句后的空格，拼接同一行的短句时不会丢掉英文单词间距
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
    """在段与段之间分配总行数，保证总行数不超过 max_lines。"""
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
    # 每个短句至少要能单独放下一行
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
        # 尽量避免拆开英文单词/数字，只有实在排不下才允许
        penalty += unit * 1.5
    if prev_ch in CLAUSE_BREAKS or prev_ch in CLOSING_PUNCT:
        pass  # 标点后断行最自然
    elif prev_ch.isspace():
        penalty += unit * 0.02
    else:
        penalty += unit * 0.12
    if pos in protected:
        penalty += unit * 0.8
    if prev_ch == next_ch:
        penalty += unit * 0.45  # 不拆「好好」这类叠词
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
    # 快速剪枝：即使没有断行损失也放不下这么多行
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
    # 按约 10 字/行设定行数上限（最多 6 行），避免短句被拆得太碎
    fallback_lines = min(
        BODY_MAX_LINES, max(len(paragraphs), 2, math.ceil(total_chars / 10))
    )
    clause_lines_cap = min(
        BODY_MAX_LINES, max(len(paragraphs), 3, math.ceil(total_chars / 10))
    )

    # 第一优先：所有断行都落在标点处（或整段一行），短句均衡分组
    for size in range(BODY_MAX_SIZE, PUNCT_LAYOUT_MIN_SIZE - 1, -BODY_SIZE_STEP):
        font = get_font(size, "body")
        lines = _layout_clauses(paragraphs, font, max_width_scaled, clause_lines_cap)
        if lines is not None:
            line_height = round(size * LINE_HEIGHT_RATIO)
            total_height = line_height * len(lines)
            if len(lines) <= clause_lines_cap and total_height <= BODY_MAX_HEIGHT:
                return BodyLayout(font, lines, size, line_height, total_height)

    # 第二优先：长句超出单行，按行宽均衡拆分（不拆常用短语、不拆叠词）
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
# 绘制（2× 超采样画布）
# ---------------------------------------------------------------------------
def _draw_heart(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    width: float,
    height: float,
    fill: tuple[int, int, int] = PALETTE_RGB[COLOR_INDEX["red"]],
) -> None:
    """用参数方程画平滑心形；坐标均为超采样后的像素。"""
    points: list[tuple[float, float]] = []
    steps = 128
    for i in range(steps):
        t = 2 * math.pi * i / steps
        x = 16 * math.sin(t) ** 3
        y = -(13 * math.cos(t) - 5 * math.cos(2 * t) - 2 * math.cos(3 * t) - math.cos(4 * t))
        points.append((x, y))
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    scale_x = width / (max_x - min_x)
    scale_y = height / (max_y - min_y)
    center_x = (min_x + max_x) / 2
    center_y = (min_y + max_y) / 2
    scaled = [
        (cx + (x - center_x) * scale_x, cy + (y - center_y) * scale_y)
        for x, y in points
    ]
    draw.polygon(scaled, fill=fill)


def _draw_header(draw: ImageDraw.ImageDraw, label: str) -> None:
    label_text = f"来自 · {label}"
    max_width = (DESIGN_WIDTH - 72) * SUPERSAMPLE
    heart_w = 19 * SUPERSAMPLE
    heart_h = 17 * SUPERSAMPLE
    gap = 9 * SUPERSAMPLE
    chosen_font = get_font(HEADER_FONT_SIZES[-1], "header")
    text_width = 0.0
    for size in HEADER_FONT_SIZES:
        font = get_font(size, "header")
        text_width = font.getlength(label_text)
        chosen_font = font
        if heart_w + gap + text_width <= max_width:
            break

    total = heart_w + gap + text_width
    start_x = (DESIGN_WIDTH * SUPERSAMPLE - total) / 2
    center_y = HEADER_CENTER_Y * SUPERSAMPLE
    _draw_heart(
        draw,
        start_x + heart_w / 2,
        center_y,
        heart_w,
        heart_h,
    )
    draw.text(
        (start_x + heart_w + gap, center_y),
        label_text,
        font=chosen_font,
        fill=PALETTE_RGB[COLOR_INDEX["black"]],
        anchor="lm",
    )
    # 克制的黄色小短线
    cx = DESIGN_WIDTH * SUPERSAMPLE / 2
    y = ACCENT_CENTER_Y * SUPERSAMPLE
    half_w = ACCENT_WIDTH * SUPERSAMPLE / 2
    half_h = ACCENT_HEIGHT * SUPERSAMPLE / 2
    draw.rounded_rectangle(
        [cx - half_w, y - half_h, cx + half_w, y + half_h],
        radius=half_h,
        fill=PALETTE_RGB[COLOR_INDEX["yellow"]],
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
            fill=PALETTE_RGB[COLOR_INDEX["black"]],
            anchor="mm",
        )


def _draw_footer(draw: ImageDraw.ImageDraw) -> None:
    font = get_font(FOOTER_FONT_SIZE, "footer")
    draw.text(
        (DESIGN_WIDTH * SUPERSAMPLE / 2, FOOTER_CENTER_Y * SUPERSAMPLE),
        "来自爱的信 · letters-from-love",
        font=font,
        fill=PALETTE_RGB[COLOR_INDEX["black"]],
        anchor="mm",
    )


def render_image(text: object, from_label: object = "宝贝") -> Image.Image:
    """渲染 480×720 的平滑 RGB 预览图（由 2× 超采样 LANCZOS 缩放而来）。"""
    cleaned = validate_text(text)
    label = normalize_label(from_label)
    layout = _plan_body(cleaned)
    canvas = _new_canvas()
    draw = ImageDraw.Draw(canvas)
    _draw_header(draw, label)
    _draw_body(draw, layout)
    _draw_footer(draw)
    return canvas.resize((DESIGN_WIDTH, DESIGN_HEIGHT), Image.Resampling.LANCZOS)


# ---------------------------------------------------------------------------
# 平滑图 → 6 色索引 → 旋转/打包/校验
# ---------------------------------------------------------------------------
def _map_rgb_to_index(r: int, g: int, b: int) -> int:
    """把平滑 RGB 映射到合法 6 色索引：按白底到各墨色的混合线段找最近色。"""
    key = (r << 16) | (g << 8) | b
    cached = _rgb_index_cache.get(key)
    if cached is not None:
        return cached

    wr, wg, wb = PALETTE_RGB[WHITE_INDEX]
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
    """把 480×720 平滑 RGB 图映射成 P 模式 6 色索引图（索引均在合法集合内）。"""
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
    """把平滑设计图（或 P 模式索引图）转成 172800 字节的 4-bit 六色索引帧。"""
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
    """渲染一条来信，返回 (172800 字节帧, 480×720 平滑 RGB 预览图)。"""
    image = render_image(text, from_label)
    frame = image_to_frame(image)
    return frame, image


def save_preview(image: Image.Image, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    image.convert("RGB").save(str(path), format="PNG", optimize=True)


def save_buffer_preview(image: Image.Image, path: Path) -> None:
    """保存旋转后的 720×480 逻辑缓冲区预览（方便核对方向）。"""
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
                raise RenderError(
                    f"排版行数不符合预期：{text!r} -> {layout['lines']}"
                )
            frame, image = render_message(text, label)
            stats = validate_frame(frame)
            assert image.size == (DESIGN_WIDTH, DESIGN_HEIGHT)
            if stats["index_counts"][0] == 0:
                raise RenderError(f"样例「{text}」没有渲染出黑色文字。")
            if stats["index_counts"][COLOR_INDEX["red"]] == 0:
                raise RenderError(f"样例「{text}」没有画出来源小爱心。")

        # 关键断行：标点处断行、不硬拆「好好吃饭」「不要太努力」等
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

        # 无标点长句：均衡、不出现行首标点和孤字行
        long_text = "今天天气真好呀我们一起去公园好好吃饭散步聊天晒太阳看云朵"
        long_layout = layout_body(long_text)
        if len(long_layout["lines"]) > 4:
            raise RenderError(f"长句行数过多：{long_layout['lines']}")
        joined = "".join(long_layout["lines"])
        if joined != long_text:
            raise RenderError("长句排版后文字丢失或被改写")
        for line in long_layout["lines"]:
            if len(line) <= 1:
                raise RenderError(f"出现孤字行：{long_layout['lines']}")
            if line[0] in CLOSING_PUNCT:
                raise RenderError(f"出现行首标点：{long_layout['lines']}")
        if not any("好好吃饭" in line for line in long_layout["lines"]):
            raise RenderError(f"常用短语被拆开了：{long_layout['lines']}")

        # 边界：1 字、60 字、换行
        for text in ("好", "爱" * MAX_TEXT_CHARS, "第一行\n第二行", "  前后空格  "):
            frame, image = render_message(text, "宝贝")
            validate_frame(frame)
            if image.mode != "RGB":
                raise RenderError("预览图应为平滑 RGB 图")
            long_layout = layout_body(text)
            if len(long_layout["lines"]) > BODY_MAX_LINES:
                raise RenderError(f"排版行数超过上限：{text!r}")
        sixty = layout_body("爱" * MAX_TEXT_CHARS)
        line_lengths = [len(line) for line in sixty["lines"]]
        if max(line_lengths) - min(line_lengths) > 1:
            raise RenderError(f"60 字排版不够均衡：{line_lengths}")

        for bad in ("", "   \n ", "爱" * (MAX_TEXT_CHARS + 1)):
            try:
                render_message(bad, "宝贝")
            except RenderError:
                pass
            else:
                raise RenderError(f"非法正文未被拦截：{bad!r}")

        # 旋转 270 与低半字节优先也能生成合法帧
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

        frame, _ = render_message("记得喝水", "宝贝")
        stats = validate_frame(frame)
        fonts = font_info()
        print(
            "render.py 自检通过："
            f"{stats['bytes']} 字节，{stats['pixels']} 像素，"
            f"颜色计数 {stats['index_counts']}；字体 {fonts['body']}"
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
