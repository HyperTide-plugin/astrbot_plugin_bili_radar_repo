"""本地渲染推送卡片（Pillow）。

布局参数：
    * 整图是一张白色圆角卡（radius 35），四角透明；
    * 头像 100 圆、昵称（大会员粉色）、时间 `YYYY年MM月dd日 HH:mm`；
    * 正文 40 号 / 行高 56 / 左右 25；
    * 配图 1 张全宽、2 或 4 张两列、3/5+ 张三列；
    * 底部只有动态链接（可选自定义页脚）。
"""

from __future__ import annotations

import glob
import io
import os
import re
from typing import Optional

try:
    from PIL import Image, ImageDraw, ImageFont, ImageOps
except Exception:  # pragma: no cover - 没装 Pillow 就降级
    Image = ImageDraw = ImageFont = ImageOps = None


FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJKsc-Regular.otf",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
    "/usr/share/fonts/google-droid/DroidSansFallback.ttf",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "/System/Library/Fonts/PingFang.ttc",
]

BOLD_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
]

EMOJI_CANDIDATES = [
    "C:/Windows/Fonts/seguiemj.ttf",
    "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
    "/usr/share/fonts/noto/NotoColorEmoji.ttf",
    "/usr/share/fonts/truetype/noto-emoji/NotoColorEmoji.ttf",
    "/usr/share/fonts/opentype/noto/NotoColorEmoji.ttf",
    "/usr/share/fonts/google-noto-emoji/NotoColorEmoji.ttf",
    "/usr/share/fonts/noto-emoji/NotoColorEmoji.ttf",
    "/usr/share/fonts/emoji/NotoColorEmoji.ttf",
    "/usr/share/fonts/truetype/noto-color-emoji/NotoColorEmoji.ttf",
    "/System/Library/Fonts/Apple Color Emoji.ttc",
]

WIDTH = 1000
MAX_HEIGHT = 5000
CARD_RADIUS = 35
TEXT_MARGIN = 25
IMAGE_MARGIN = 10

HEADER_Y = 50
AVATAR_SIZE = 100
BODY_Y = 200
NAME_SIZE = 42
TIME_SIZE = 28
BODY_SIZE = 40
BODY_LINE_H = 56
EMOJI_SIZE = 48
ROW_GAP = 10

TEXT_MAIN = (20, 20, 20)
TEXT_SUB = (139, 146, 158)
MENTION = (30, 111, 255)
TOPIC = (255, 102, 153)
VIP_PINK = (251, 114, 153)
FORWARD_BG = (244, 244, 244)
LINK = (0, 174, 236)
BADGE = (251, 114, 153)

_font_cache: dict[tuple[int, bool], object] = {}
_emoji_cache: dict[int, object] = {}
_emoji_bitmap_cache: dict[tuple, object] = {}
_regular_path: Optional[str] = None
_bold_path: Optional[str] = None
_emoji_path: Optional[str] = None
_fonts_scanned = False

_MENTION_RE = re.compile(r"(@[^\s@#]{1,24})|(#[^#\s]{1,30}#)")
_EMOTE_RE = re.compile(r"\[[^\[\]\n]{1,40}\]")


def _find_fonts() -> None:
    global _regular_path, _bold_path, _emoji_path, _fonts_scanned
    if _fonts_scanned:
        return
    _fonts_scanned = True

    for path in FONT_CANDIDATES:
        if os.path.isfile(path):
            _regular_path = path
            break
    for path in BOLD_CANDIDATES:
        if os.path.isfile(path):
            _bold_path = path
            break
    for path in EMOJI_CANDIDATES:
        if os.path.isfile(path):
            _emoji_path = path
            break

    if not _regular_path:
        patterns = ["**/*CJK*", "**/*cjk*", "**/*Han*", "**/*wqy*", "**/*Hei*", "**/*Song*"]
        for pattern in patterns:
            for path in glob.glob(os.path.join("/usr/share/fonts", pattern), recursive=True):
                if path.lower().endswith((".ttc", ".ttf", ".otf")):
                    _regular_path = path
                    break
            if _regular_path:
                break

    if not _emoji_path:
        patterns = ["**/*ColorEmoji*", "**/*emoji*.ttf", "**/*emoji*.ttc", "**/*Emoji*.ttf"]
        for pattern in patterns:
            for path in glob.glob(os.path.join("/usr/share/fonts", pattern), recursive=True):
                if path.lower().endswith((".ttc", ".ttf", ".otf")):
                    _emoji_path = path
                    break
            if _emoji_path:
                break

    if not _bold_path:
        _bold_path = _regular_path


def refresh_fonts() -> None:
    """装完字体后调用：清空缓存并重新扫描。"""
    global _regular_path, _bold_path, _emoji_path, _fonts_scanned
    _fonts_scanned = False
    _regular_path = None
    _bold_path = None
    _emoji_path = None
    _font_cache.clear()
    _emoji_cache.clear()
    _emoji_bitmap_cache.clear()
    _find_fonts()


def available() -> bool:
    if Image is None:
        return False
    _find_fonts()
    return _regular_path is not None


def font(size: int, bold: bool = False):
    key = (size, bold)
    if key in _font_cache:
        return _font_cache[key]
    path = _bold_path if bold and _bold_path else _regular_path
    try:
        face = ImageFont.truetype(path, size)
    except Exception:
        face = ImageFont.load_default()
    _font_cache[key] = face
    return face


def emoji_font(size: int):
    """返回能加载的 emoji 字体；NotoColorEmoji 是单一位图字号，可能不等于 size。"""
    if not _emoji_path:
        return None
    if size in _emoji_cache:
        return _emoji_cache[size]
    face = None
    for candidate in dict.fromkeys([size, 109, 136, 128, 160, 96, 64, 48, 32]):
        try:
            face = ImageFont.truetype(_emoji_path, candidate)
            break
        except Exception:
            continue
    _emoji_cache[size] = face
    return face


def emoji_bitmap(face, ch: str, target: int = EMOJI_SIZE):
    """把 emoji 在字体原字号下画出来，再缩放到 target（处理位图字体）。"""
    if face is None:
        return None
    key = (getattr(face, "path", ""), getattr(face, "size", 0), ch, target)
    if key in _emoji_bitmap_cache:
        return _emoji_bitmap_cache[key]
    try:
        box = face.getbbox(ch)
        width = max(1, box[2] - box[0])
        height = max(1, box[3] - box[1])
        raw = Image.new("RGBA", (width + 8, height + 8), (0, 0, 0, 0))
        ImageDraw.Draw(raw).text(
            (4 - box[0], 4 - box[1]), ch, font=face, fill=(0, 0, 0, 255),
            embedded_color=True,
        )
        raw = raw.crop(raw.getbbox() or (0, 0, 1, 1))
        raw.thumbnail((target, target), Image.LANCZOS)
        out = Image.new("RGBA", (target, target), (0, 0, 0, 0))
        out.paste(raw, ((target - raw.width) // 2, (target - raw.height) // 2), raw)
    except Exception:
        out = None
    _emoji_bitmap_cache[key] = out
    return out


def has_emoji_font() -> bool:
    _find_fonts()
    return _emoji_path is not None and emoji_font(EMOJI_SIZE) is not None


def font_paths() -> dict[str, object]:
    """诊断用：当前实际选中的中文字体、emoji 字体路径和可加载性。"""
    _find_fonts()
    return {
        "regular": _regular_path or "",
        "emoji": _emoji_path or "",
        "emoji_loadable": _emoji_path is not None and emoji_font(EMOJI_SIZE) is not None,
    }


def _is_emoji(ch: str) -> bool:
    code = ord(ch)
    return (
        0x1F000 <= code <= 0x1FAFF
        or 0x2600 <= code <= 0x27BF
        or 0xFE00 <= code <= 0xFE0F
        or code == 0x200D
        or 0x1F1E6 <= code <= 0x1F1FF
    )


def _strip_emoji(text: str) -> str:
    return "".join(ch for ch in text if not _is_emoji(ch))


def runs(text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    pos = 0
    for match in _MENTION_RE.finditer(text):
        if match.start() > pos:
            out.append((text[pos:match.start()], "normal"))
        token = match.group(0)
        out.append((token, "mention" if token.startswith("@") else "topic"))
        pos = match.end()
    if pos < len(text):
        out.append((text[pos:], "normal"))
    return [(chunk, kind) for chunk, kind in out if chunk]


def prepare_emotes(text: str, emotes: Optional[dict[str, bytes]] = None):
    """把已知的 [表情] token 换成私有区字符，返回 (新文本, {字符: 表情字节})。"""
    if not emotes:
        return text, {}
    mapping: dict[str, bytes] = {}

    def repl(match) -> str:
        token = match.group(0)
        data = emotes.get(token)
        if not data:
            return token
        ch = chr(0xE000 + len(mapping))
        mapping[ch] = data
        return ch

    return _EMOTE_RE.sub(repl, text), mapping


def wrap(draw, text: str, face, max_width: int) -> list[str]:
    lines: list[str] = []
    for paragraph in text.split("\n"):
        paragraph = paragraph.rstrip()
        if not paragraph:
            lines.append("")
            continue
        current = ""
        for ch in paragraph:
            trial = current + ch
            if draw.textlength(trial, font=face) <= max_width:
                current = trial
                continue
            if current:
                lines.append(current)
            current = ch
        if current:
            lines.append(current)
    return lines


def image_columns(count: int) -> int:
    """配图分栏规则：1 张全宽；2/4 张两列；3/5+ 张三列。"""
    if count <= 1:
        return 1
    return 2 if count in (2, 4) else 3


def _round_avatar(data: bytes, size: int):
    img = Image.open(io.BytesIO(data)).convert("RGB")
    img = ImageOps.fit(img, (size, size), Image.LANCZOS)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size, size), fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(img, (0, 0), mask)
    return out


def _cover(data: bytes, width: int, height: int):
    img = Image.open(io.BytesIO(data)).convert("RGB")
    return ImageOps.fit(img, (width, height), Image.LANCZOS)


def _fit_width(data: bytes, width: int, max_height: int = 2000):
    """把单图缩到不超宽、不超高；两个方向用同一个比例，绝不拉伸，也不放大。"""
    img = Image.open(io.BytesIO(data)).convert("RGB")
    scale = min(1.0, width / max(1, img.width), max_height / max(1, img.height))
    if scale < 1.0:
        img = img.resize(
            (max(1, round(img.width * scale)), max(1, round(img.height * scale))),
            Image.LANCZOS,
        )
    return img


def _rounded(img, radius: int):
    mask = Image.new("L", img.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, img.width, img.height), radius=radius, fill=255)
    out = Image.new("RGBA", img.size, (0, 0, 0, 0))
    out.paste(img, (0, 0), mask)
    return out


def _draw_rich_line(canvas, draw, x: int, y: int, chars, face, emoji_face, emote_imgs) -> None:
    cursor = x
    for ch, color in chars:
        if ch in emote_imgs:
            img = emote_imgs[ch]
            canvas.paste(img, (int(cursor), int(y - 4)), img)
            cursor += EMOJI_SIZE
            continue
        if _is_emoji(ch):
            if emoji_face is None:
                cursor += EMOJI_SIZE
                continue
            glyph = emoji_bitmap(emoji_face, ch, EMOJI_SIZE)
            if glyph is not None:
                canvas.paste(glyph, (int(cursor), int(y - 4)), glyph)
            cursor += EMOJI_SIZE
            continue
        draw.text((cursor, y), ch, font=face, fill=color)
        cursor += draw.textlength(ch, font=face)


def _layout_body(draw, text: str, face, emoji_face, max_width: int, emote_map=None):
    lines: list[tuple[list[tuple[str, tuple]], bool]] = []
    color_map = {"normal": TEXT_MAIN, "mention": MENTION, "topic": TOPIC}
    emote_map = emote_map or {}
    current: list[tuple[str, tuple]] = []
    width = 0.0
    for chunk, kind in runs(_strip_emoji(text) if emoji_face is None else text):
        color = color_map[kind]
        for ch in chunk:
            if ch == "\n":
                if current:
                    lines.append((current, False))
                    current = []
                    width = 0.0
                lines.append(([], True))
                continue
            if ch in emote_map:
                w = EMOJI_SIZE
            elif _is_emoji(ch) and emoji_face:
                w = EMOJI_SIZE
            else:
                w = draw.textlength(ch, font=face)
            if width + w > max_width and current:
                lines.append((current, False))
                current = []
                width = 0.0
            current.append((ch, color))
            width += w
    if current:
        lines.append((current, False))
    return lines


def _draw_badge(draw, x: int, y: int, text: str, color) -> None:
    face = font(22, True)
    w = draw.textlength(text, font=face) + 20
    draw.rounded_rectangle((x, y, x + w, y + 34), radius=17, fill=color)
    draw.text((x + 10, y + 4), text, font=face, fill=(255, 255, 255))


def render_card(
    *,
    nick: str,
    text: str = "",
    title: str = "",
    time_text: str = "",
    link: str = "",
    kind: str = "动态",
    avatar: Optional[bytes] = None,
    images: Optional[list[bytes]] = None,
    footer: str = "",
    vip: bool = False,
    official: int = -1,
    forward: Optional[dict] = None,
    emotes: Optional[dict[str, bytes]] = None,
) -> Optional[bytes]:
    """画一张动态卡片，返回 PNG（RGBA，四角透明）。"""
    if not available():
        return None

    images = images or []
    inner = WIDTH - TEXT_MARGIN * 2
    measure = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    body_face = font(BODY_SIZE)
    emoji_face = emoji_font(EMOJI_SIZE)

    text, emote_map = prepare_emotes(text, emotes or {})
    emote_imgs: dict[str, object] = {}
    for ch, data in emote_map.items():
        try:
            im = Image.open(io.BytesIO(data)).convert("RGBA")
            emote_imgs[ch] = im.resize((EMOJI_SIZE, EMOJI_SIZE), Image.LANCZOS)
        except Exception:
            emote_imgs[ch] = None

    title_lines = wrap(measure, _strip_emoji(title), font(36, True), inner) if title else []
    body_lines = _layout_body(measure, text, body_face, emoji_face, inner, emote_map)
    body_h = sum(BODY_LINE_H if chars else 16 for chars, _ in body_lines)

    # 配图：按分栏规则排列
    cols = image_columns(len(images))
    prepared: list = []
    cell_w = inner if cols == 1 else (inner - IMAGE_MARGIN * (cols + 1)) // cols
    for data in images[:9]:
        try:
            if cols == 1:
                prepared.append(_rounded(_fit_width(data, cell_w), 10))
            else:
                prepared.append(_rounded(_cover(data, cell_w, cell_w), 10))
        except Exception:
            continue

    grid_h = 0
    if prepared:
        rows = (len(prepared) + cols - 1) // cols
        grid_h = rows * prepared[0].height + (rows - 1) * ROW_GAP

    # 转发原动态
    fwd = forward or {}
    fwd_lines = []
    fwd_h = 0
    if fwd.get("text"):
        fwd_lines = _layout_body(measure, fwd.get("text") or "", font(30), emoji_font(36), inner - 40)
    if fwd:
        fwd_h = 60 + min(len(fwd_lines), 8) * 42 + 20
    title_h = len(title_lines) * 50 + (14 if title_lines else 0)
    footer_h = 26 + 30 + (34 if footer else 0) + 30

    def total() -> int:
        return (
            BODY_Y + title_h + body_h + ((24 + grid_h) if prepared else 0)
            + ((20 + fwd_h) if fwd else 0) + footer_h
        )

    while total() > MAX_HEIGHT and body_lines:
        body_lines.pop()
        body_h = sum(BODY_LINE_H if chars else 16 for chars, _ in body_lines)
        if body_lines and body_lines[-1][0]:
            body_lines.append(([("…", TEXT_SUB)], False))
            body_h += BODY_LINE_H
            break

    height = max(320, min(total(), MAX_HEIGHT))
    canvas = Image.new("RGBA", (WIDTH, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((0, 0, WIDTH - 1, height - 1), radius=CARD_RADIUS, fill=(255, 255, 255, 255))

    # 头部
    face_x, face_y = 50, HEADER_Y
    if avatar:
        try:
            av = _round_avatar(avatar, AVATAR_SIZE)
            canvas.paste(av, (face_x, face_y), av)
        except Exception:
            _draw_placeholder_avatar(draw, face_x, face_y)
    else:
        _draw_placeholder_avatar(draw, face_x, face_y)

    if official >= 0:
        _draw_badge(draw, face_x + 64, face_y + 66, "认证", BADGE if official == 0 else (0, 160, 233))

    name_x = face_x + AVATAR_SIZE + 25
    name_face = font(NAME_SIZE, True)
    name_text = _strip_emoji(nick) or "UP主"
    max_name = WIDTH - name_x - 50
    while measure.textlength(name_text, font=name_face) > max_name and len(name_text) > 1:
        name_text = name_text[:-2] + "…"
    draw.text((name_x, face_y + 2), name_text, font=name_face,
              fill=VIP_PINK if vip else TEXT_MAIN)
    sub = time_text or kind
    draw.text((name_x, face_y + 58), sub, font=font(TIME_SIZE), fill=TEXT_SUB)

    # 标题
    y = BODY_Y
    for line in title_lines:
        draw.text((TEXT_MARGIN, y), line, font=font(36, True), fill=TEXT_MAIN)
        y += 50
    if title_lines:
        y += 14

    # 正文
    for chars, empty in body_lines:
        if y + BODY_LINE_H > height - footer_h:
            draw.text((TEXT_MARGIN, y), "…", font=body_face, fill=TEXT_SUB)
            break
        if empty:
            y += 16
            continue
        _draw_rich_line(canvas, draw, TEXT_MARGIN, y, chars, body_face, emoji_face, emote_imgs)
        y += BODY_LINE_H

    # 配图
    if prepared:
        y += 24
        for idx, img in enumerate(prepared):
            row, col = divmod(idx, cols)
            if cols == 1:
                px = (WIDTH - img.width) // 2
            else:
                px = IMAGE_MARGIN + col * (cell_w + IMAGE_MARGIN)
            py = y + row * (img.height + ROW_GAP)
            canvas.paste(img, (px, py), img)
        y += grid_h

    # 转发灰块
    if fwd:
        y += 20
        block_h = fwd_h
        draw.rounded_rectangle(
            (IMAGE_MARGIN, y, WIDTH - IMAGE_MARGIN, y + block_h), radius=16, fill=FORWARD_BG
        )
        fy = y + 16
        draw.text((IMAGE_MARGIN + 20, fy), f"@{fwd.get('nick') or '原UP'}", font=font(30, True), fill=MENTION)
        fy += 44
        for chars, empty in fwd_lines[:8]:
            if empty:
                fy += 10
                continue
            _draw_rich_line(canvas, draw, IMAGE_MARGIN + 20, fy, chars, font(30), emoji_font(36), {})
            fy += 42
        y += block_h

    # 页脚：只有链接 + 可选自定义文字
    link_y = height - 30 - 30 - (34 if footer else 0)
    if footer:
        fw = measure.textlength(footer, font=font(26))
        draw.text((WIDTH - TEXT_MARGIN - fw, link_y), footer, font=font(26), fill=TEXT_SUB)
        link_y += 34
    link_text = link.replace("https://", "").replace("http://", "")
    if len(link_text) > 52:
        link_text = link_text[:52] + "…"
    lw = measure.textlength(link_text, font=font(26))
    draw.text((WIDTH - TEXT_MARGIN - lw, link_y), link_text, font=font(26), fill=LINK)

    buf = io.BytesIO()
    canvas.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _draw_placeholder_avatar(draw, x: int, y: int) -> None:
    draw.ellipse((x, y, x + AVATAR_SIZE, y + AVATAR_SIZE), fill=(238, 240, 244))
    draw.text((x + AVATAR_SIZE / 2, y + AVATAR_SIZE / 2), "B",
              font=font(50, True), fill=(170, 176, 188), anchor="mm")
