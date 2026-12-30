"""用代码把图上的简体文字换成繁体（字形由字体文件保证，不让出图模型画字）。

输入是“已去水印、但说明文字还在”的图。对每一行文字：
1. 看图模型给出大致位置和文字颜色（它的坐标会偏半行左右，只用来圈定范围）；
2. 在这个范围里按颜色找出文字像素，得到精确的行位置；
3. 用同一列上非文字像素的颜色把原字抹掉（适用于纯色或渐变的底条；底色太花则放弃）；
4. 用字体文件把繁体字写在原位置，字高与原文字一致。
任何一步不可靠就抛 OverlayError，由调用方退回“图上不留文字”。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from statistics import median, pstdev

from PIL import Image, ImageDraw, ImageFont

from app.config import get_settings, project_path

FONT_CANDIDATES = (
    r"C:\Windows\Fonts\msjhbd.ttc",  # 微軟正黑體 粗體
    r"C:\Windows\Fonts\msjh.ttc",
    r"C:\Windows\Fonts\mingliu.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
)
COLOR_TOLERANCE = 70  # 与文字颜色的距离（三通道绝对差之和）小于它算文字像素
ROW_ON = 0.03  # 一行里文字像素占比超过它，算文字行的一部分
MAX_BACKGROUND_SPREAD = 22.0  # 同一列上背景像素亮度的标准差超过它，说明底色太花，抹不干净
PAD = 3


class OverlayError(Exception):
    pass


@dataclass(frozen=True)
class Line:
    left: int
    top: int
    right: int
    bottom: int
    color: tuple[int, int, int]

    @property
    def height(self) -> int:
        return self.bottom - self.top


def font_path() -> str:
    custom = get_settings().overlay_font_path
    if custom:
        path = project_path(custom)
        if not path.is_file():
            raise OverlayError(f"找不到 OVERLAY_FONT_PATH 指定的字体：{path}")
        return str(path)
    for candidate in FONT_CANDIDATES:
        if Path(candidate).is_absolute() and Path(candidate).is_file():
            return candidate
    raise OverlayError("找不到繁体中文字体，请安装微軟正黑體、fonts-noto-cjk 或设置 OVERLAY_FONT_PATH")


def load_font(size: int) -> ImageFont.FreeTypeFont:
    path = font_path()
    index = get_settings().overlay_font_index
    # Ubuntu 的 Noto Sans CJK 合集默认是日文字形，台湾字形位于第 4 个字体。
    if index is None:
        index = 3 if Path(path).name in {"NotoSansCJK-Bold.ttc", "NotoSansCJK-Regular.ttc"} else 0
    try:
        return ImageFont.truetype(path, size, index=index)
    except (OSError, ValueError, OverflowError) as exc:
        raise OverlayError(f"无法加载字体 {path}，请检查字体文件和索引 {index}") from exc


def parse_color(value: str) -> tuple[int, int, int]:
    text = (value or "").strip().lstrip("#")
    if len(text) != 6:
        raise OverlayError(f"文字颜色无效：{value!r}")
    try:
        return tuple(int(text[i : i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        raise OverlayError(f"文字颜色无效：{value!r}") from None


def _distance(pixel, color) -> int:
    return abs(pixel[0] - color[0]) + abs(pixel[1] - color[1]) + abs(pixel[2] - color[2])


def _is_text(pixel, color) -> bool:
    return _distance(pixel, color) < COLOR_TOLERANCE


def _runs(flags: list[bool], min_len: int, max_gap: int = 1) -> list[tuple[int, int]]:
    """把连续为真的区间找出来（允许小间断），返回 [(起, 止))。"""
    runs, start, gap = [], None, 0
    for index, on in enumerate(flags + [False] * (max_gap + 1)):
        if on:
            start = index if start is None else start
            gap = 0
        elif start is not None:
            gap += 1
            if gap > max_gap:
                end = index - gap + 1
                if end - start >= min_len:
                    runs.append((start, end))
                start, gap = None, 0
    return runs


def _group(boxes) -> list[list[int]]:
    """把上下紧挨着的行归为一组（各组内按从上到下排列）。"""
    order = sorted(range(len(boxes)), key=lambda i: boxes[i][1])
    groups: list[list[int]] = []
    for index in order:
        if groups:
            previous = boxes[groups[-1][-1]]
            if boxes[index][1] - previous[3] < 0.6 * max(previous[3] - previous[1], 0.01):
                groups[-1].append(index)
                continue
        groups.append([index])
    return groups


def _pick_rows(rows: list[tuple[int, int]], centers: list[float], window_height: int) -> list[tuple[int, int]]:
    """从按颜色找到的若干横条里，挑出与预期各行对应的那几条。

    贴着搜索范围上下边缘的横条是被截断的背景（例如文字上方的白色沙发），先去掉；
    仍多于预期时，取“与预期位置的偏移最一致”的相邻几条（看图模型给的坐标整体偏移，但行距是对的）。
    """
    rows = [r for r in rows if r[0] > 0 and r[1] < window_height]
    count = len(centers)
    if len(rows) < count:
        raise OverlayError(f"按颜色只找到 {len(rows)} 行文字，预期 {count} 行")
    best, best_spread = None, None
    for start in range(len(rows) - count + 1):
        subset = rows[start : start + count]
        offsets = [(top + bottom) / 2 - center for (top, bottom), center in zip(subset, centers)]
        spread = max(offsets) - min(offsets) + abs(sum(offsets) / count) * 0.01
        if best_spread is None or spread < best_spread:
            best, best_spread = subset, spread
    return best


def locate_lines(image: Image.Image, rough_boxes: list[tuple[float, float, float, float]], colors: list[tuple[int, int, int]]) -> list[Line]:
    """rough_boxes：每行文字的大致位置（相对坐标 左、上、右、下）。返回一一对应的精确位置。"""
    rgb = image.convert("RGB")
    width, height = rgb.size
    pixels = rgb.load()
    result: dict[int, Line] = {}
    for group in _group(rough_boxes):
        boxes = [rough_boxes[i] for i in group]
        color = colors[group[0]]
        line_height = max(b[3] - b[1] for b in boxes)
        x0 = max(0, int((min(b[0] for b in boxes) - 0.04) * width))
        x1 = min(width, int((max(b[2] for b in boxes) + 0.02) * width))
        y0 = max(0, int((min(b[1] for b in boxes) - 1.2 * line_height) * height))
        y1 = min(height, int((max(b[3] for b in boxes) + 1.2 * line_height) * height))
        if x1 - x0 < 8 or y1 - y0 < 8:
            raise OverlayError("文字的大致位置无效")
        share = [sum(_is_text(pixels[x, y], color) for x in range(x0, x1)) / (x1 - x0) for y in range(y0, y1)]
        rows = _runs([v > ROW_ON for v in share], min_len=max(5, int(0.012 * height)))
        rows = _pick_rows(rows, [((b[1] + b[3]) / 2) * height - y0 for b in boxes], y1 - y0)
        for index, (top, bottom) in zip(group, rows):
            max_gap = int(1.2 * (bottom - top))  # 字与字之间的空隙不会超过一个字宽多一点
            left = right = None
            for x in range(x0, width):
                if sum(_is_text(pixels[x, y], color) for y in range(y0 + top, y0 + bottom)) >= 2:
                    left = x if left is None else left
                    right = x
                elif right is not None and x - right > max_gap:
                    break
            if left is None:
                raise OverlayError("找不到文字的左右边界")
            result[index] = Line(left, y0 + top, right + 1, y0 + bottom, color)
    return [result[i] for i in range(len(rough_boxes))]


def erase_lines(image: Image.Image, lines: list[Line]) -> Image.Image:
    """把文字抹掉：取文字框里明显不是文字的像素作为底色，左半和右半各取中位数，中间线性过渡。底色太花时抛错。"""
    result = image.convert("RGB").copy()
    pixels = result.load()
    width, height = result.size
    for line in lines:
        top, bottom = max(0, line.top - PAD), min(height, line.bottom + PAD)
        left, right = max(0, line.left - PAD), min(width, line.right + PAD)
        box = [(x, pixels[x, y]) for x in range(left, right) for y in range(top, bottom)]
        distances = sorted(_distance(p, line.color) for _, p in box)
        far = distances[int(len(distances) * 0.9)]  # 离文字颜色最远的那批像素就是底色
        clean = [(x, p) for x, p in box if _distance(p, line.color) >= 0.8 * far and not _is_text(p, line.color)]
        if len(clean) < 40:
            raise OverlayError("文字周围没有足够的底色可参考")
        # 底色花不花，看紧贴文字上下的两条窄带（那里没有文字，是纯底色）
        ring = [
            pixels[x, y]
            for band in (range(max(0, top - 4), top), range(bottom, min(height, bottom + 4)))
            for y in band
            for x in range(left, right)
            if not _is_text(pixels[x, y], line.color)
        ]
        if len(ring) < 40 or pstdev(sum(p) / 3 for p in ring) > MAX_BACKGROUND_SPREAD:
            raise OverlayError("文字下面的底色太花，代码抹不干净")
        count = max(2, min(8, (right - left) // 40))
        step = (right - left) / count
        anchors = []  # (竖条中心 x, 这一条的底色)
        for index in range(count):
            lo, hi = left + index * step, left + (index + 1) * step
            sample = [p for x, p in clean if lo <= x < hi]
            if len(sample) >= 8:
                anchors.append(((lo + hi) / 2, tuple(median(channel) for channel in zip(*sample))))
        if len(anchors) < 2:
            raise OverlayError("文字周围没有足够的底色可参考")
        for x in range(left, right):
            after = next((i for i, (cx, _) in enumerate(anchors) if cx >= x), len(anchors))
            (x_a, color_a), (x_b, color_b) = anchors[max(0, min(after, len(anchors) - 1) - 1)], anchors[min(after, len(anchors) - 1)]
            t = 0.0 if x_b == x_a else min(1.0, max(0.0, (x - x_a) / (x_b - x_a)))
            fill = tuple(int(round(a + (b - a) * t)) for a, b in zip(color_a, color_b))
            for y in range(top, bottom):
                pixels[x, y] = fill
    return result


def draw_lines(image: Image.Image, lines: list[Line], texts: list[str]) -> Image.Image:
    """按给定位置写字，返回新图。字高与原文字行高一致，超出右边界时缩小。"""
    result = image.convert("RGB").copy()
    draw = ImageDraw.Draw(result)
    margin = int(result.width * 0.02)
    for line, text in zip(lines, texts):
        if not text:
            continue
        size = max(8, line.height)
        for _ in range(4):  # 让实际字高贴合行高
            box = draw.textbbox((0, 0), text, font=load_font(size))
            actual = box[3] - box[1]
            if actual == 0 or abs(actual - line.height) <= 1:
                break
            size = max(8, round(size * line.height / actual))
        font = load_font(size)
        box = draw.textbbox((0, 0), text, font=font)
        available = result.width - margin - line.left
        if box[2] - box[0] > available:
            font = load_font(max(8, int(size * available / (box[2] - box[0]))))
            box = draw.textbbox((0, 0), text, font=font)
        draw.text((line.left - box[0], line.top - box[1]), text, font=font, fill=line.color)
    return result


def _extent(image: Image.Image, line: Line) -> Line | None:
    """line 的行位置来自原图；在 image（去水印后的图）上重新量这一行文字的左右范围。这一行已经没有字则返回 None。"""
    pixels = image.convert("RGB").load()
    max_gap = int(1.2 * line.height)
    left = right = None
    for x in range(max(0, line.left - 8), image.width):
        if sum(_is_text(pixels[x, y], line.color) for y in range(line.top, line.bottom)) >= 2:
            left = x if left is None else left
            right = x
        elif right is not None and x - right > max_gap:
            break
        elif left is None and x - line.left > max_gap:
            break
    return None if left is None else Line(left, line.top, right + 1, line.bottom, line.color)


def replace_text(image: Image.Image, rough_boxes, colors, texts: list[str], reference: Image.Image | None = None) -> Image.Image:
    """定位 → 抹掉原字 → 写上新字。texts 里的空字符串表示这一行只抹掉、不写。

    reference 是与 image 同尺寸的原图。出图模型去水印时有时会顺手擦掉某一行说明文字，
    所以文字的位置以原图为准；image 上还留着的字再按实际范围抹掉。
    """
    if reference is not None and reference.size != image.size:
        raise OverlayError("原图与待处理图尺寸不一致")
    lines = locate_lines(reference if reference is not None else image, rough_boxes, colors)
    remaining = [extent for extent in (_extent(image, line) for line in lines) if extent]
    return draw_lines(erase_lines(image, remaining), lines, texts)
