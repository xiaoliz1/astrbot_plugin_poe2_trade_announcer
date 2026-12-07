"""Dark PoE2 RPG trade announcement PNG card renderer (Pillow)."""

from __future__ import annotations

import asyncio
import io
import logging
import os
from pathlib import Path
from typing import Any

import aiohttp

from .localization import (
    ExchangeRates,
    canonical_currency,
    currency_name,
    format_decimal_amount,
    format_local_time,
    localize_item_name,
    rarity_badge,
)

LOGGER = logging.getLogger("astrbot_plugin_poe2_trade_announcer.card")

CARD_WIDTH = 860
PADDING_X = 24
ICON_BOX = 70

BG_CANVAS = (11, 13, 19)
BG_HEADER = (20, 24, 36)
BG_CARD = (20, 24, 36)
BG_ICON = (11, 13, 19)
BG_PRICE = (38, 31, 18)

BORDER_SUBTLE = (38, 46, 66)
BORDER_GOLD = (200, 155, 60)

TEXT_PRIMARY = (242, 234, 218)
TEXT_MUTED = (146, 158, 182)
TEXT_GOLD = (255, 209, 102)
TEXT_GREEN = (94, 240, 178)

RARITY_COLORS: dict[str, tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]] = {
    "传奇": ((232, 146, 70), (168, 92, 34), (48, 28, 16)),
    "傳奇": ((232, 146, 70), (168, 92, 34), (48, 28, 16)),
    "稀有": ((245, 216, 120), (176, 144, 54), (46, 40, 18)),
    "魔法": ((143, 180, 255), (72, 106, 176), (22, 32, 56)),
    "宝石": ((82, 209, 198), (44, 138, 132), (16, 42, 44)),
    "寶石": ((82, 209, 198), (44, 138, 132), (16, 42, 44)),
    "通货": ((222, 194, 136), (144, 118, 70), (42, 35, 22)),
    "通貨": ((222, 194, 136), (144, 118, 70), (42, 35, 22)),
    "普通": ((214, 218, 226), (108, 116, 132), (32, 36, 46)),
}

NOTO_SC_URLS = [
    "https://raw.githubusercontent.com/notofonts/noto-cjk/main/Sans/OTF/SimplifiedChinese/NotoSansCJKsc-Regular.otf",
    "https://github.com/googlefonts/noto-cjk/raw/main/Sans/OTF/SimplifiedChinese/NotoSansCJKsc-Regular.otf",
]

_FONT_LOCK = asyncio.Lock()
_RESOLVED_FONT_CACHE: str | None = None


def _candidate_system_fonts() -> list[Path]:
    paths: list[str] = []
    if os.name == "nt":
        windir = os.environ.get("WINDIR", r"C:\Windows")
        fdir = os.path.join(windir, "Fonts")
        paths.extend(
            [
                os.path.join(fdir, "msyh.ttc"),
                os.path.join(fdir, "msyhbd.ttc"),
                os.path.join(fdir, "simhei.ttf"),
                os.path.join(fdir, "simsun.ttc"),
            ]
        )
    else:
        paths.extend(
            [
                "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
                "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
                "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
                "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
                "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
                "/System/Library/Fonts/PingFang.ttc",
            ]
        )
    cached_local = Path(__file__).with_name(".font_cache") / "NotoSansCJKsc-Regular.otf"
    paths.append(str(cached_local))
    return [Path(p) for p in paths]


async def ensure_cjk_font_available(
    *, custom_path: str = "", proxy_url: str = ""
) -> str | None:
    """Locate a CJK font locally, or auto-download NotoSansSC into plugin cache."""
    global _RESOLVED_FONT_CACHE
    if custom_path and Path(custom_path).is_file():
        return custom_path
    if _RESOLVED_FONT_CACHE and Path(_RESOLVED_FONT_CACHE).is_file():
        return _RESOLVED_FONT_CACHE

    for candidate in _candidate_system_fonts():
        if candidate.is_file() and candidate.stat().st_size > 100_000:
            _RESOLVED_FONT_CACHE = str(candidate)
            return _RESOLVED_FONT_CACHE

    async with _FONT_LOCK:
        if _RESOLVED_FONT_CACHE and Path(_RESOLVED_FONT_CACHE).is_file():
            return _RESOLVED_FONT_CACHE
        target = Path(__file__).with_name(".font_cache") / "NotoSansCJKsc-Regular.otf"
        if target.is_file() and target.stat().st_size > 100_000:
            _RESOLVED_FONT_CACHE = str(target)
            return _RESOLVED_FONT_CACHE
        target.parent.mkdir(parents=True, exist_ok=True)
        timeout = aiohttp.ClientTimeout(total=45)
        proxy_kw = {"proxy": proxy_url} if proxy_url else {}
        for url in NOTO_SC_URLS:
            try:
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(url, **proxy_kw) as resp:
                        if resp.status != 200:
                            continue
                        data = await resp.read()
                        if len(data) > 500_000:
                            target.write_bytes(data)
                            _RESOLVED_FONT_CACHE = str(target)
                            LOGGER.info("已自动缓存中文字体用于成交卡片渲染：%s", target)
                            return _RESOLVED_FONT_CACHE
            except Exception as exc:
                LOGGER.debug("下载字体失败（%s）：%s", url, str(exc)[:120])
        return None


def _text_width(draw: Any, text: str, font: Any) -> int:
    if not text:
        return 0
    box = draw.textbbox((0, 0), text, font=font)
    return int(box[2] - box[0])


def _draw_vcenter(
    draw: Any, x: int, top: int, h: int, text: str, font: Any, fill: tuple[int, int, int]
) -> None:
    box = draw.textbbox((0, 0), text, font=font)
    ty = top + (h - (box[3] - box[1])) // 2 - box[1]
    draw.text((x, ty), text, font=font, fill=fill)


def _draw_pill(
    draw: Any,
    x: int,
    y: int,
    text: str,
    font: Any,
    *,
    bg: tuple[int, int, int],
    fg: tuple[int, int, int],
    border: tuple[int, int, int] | None = None,
    pad_x: int = 9,
    pad_y: int = 3,
    radius: int = 6,
) -> tuple[int, int]:
    box = draw.textbbox((0, 0), text or "测", font=font)
    w = int(box[2] - box[0]) + pad_x * 2
    h = int(box[3] - box[1]) + pad_y * 2 + 2
    draw.rounded_rectangle(
        [x, y, x + w, y + h],
        radius=radius,
        fill=bg,
        outline=border,
        width=1 if border else 0,
    )
    _draw_vcenter(draw, x + pad_x, y, h, text, font, fg)
    return w, h


def render_trade_card_png(
    *,
    title: str,
    subtitle: str,
    summary_line: str,
    trades: list[dict[str, Any]],
    rates: ExchangeRates,
    lang: str = "zh-CN",
    server_label: str = "国际服",
    mode_badge: str = "成交通知",
    icons_by_url: dict[str, bytes] | None = None,
    hidden_count: int = 0,
    font_path: str = "",
) -> bytes | None:
    """Render a dark PoE2 trade announcement PNG card; returns None if Pillow/font unavailable."""
    try:
        from PIL import Image as PILImage
        from PIL import ImageDraw, ImageFont
    except ImportError:
        return None

    resolved_font = font_path
    if not resolved_font or not Path(resolved_font).is_file():
        for cand in _candidate_system_fonts():
            if cand.is_file():
                resolved_font = str(cand)
                break
    if not resolved_font:
        return None

    try:
        f_title = ImageFont.truetype(resolved_font, 24)
        f_sub = ImageFont.truetype(resolved_font, 15)
        f_summary = ImageFont.truetype(resolved_font, 16)
        f_item = ImageFont.truetype(resolved_font, 19)
        f_price = ImageFont.truetype(resolved_font, 18)
        f_price_sub = ImageFont.truetype(resolved_font, 12)
        f_badge = ImageFont.truetype(resolved_font, 13)
        f_meta = ImageFont.truetype(resolved_font, 14)
    except OSError:
        return None

    icons = icons_by_url or {}
    row_h = 98
    row_gap = 12
    header_h = 114
    summary_h = 44 if summary_line else 0
    footer_h = 38 if hidden_count > 0 else 20
    total_h = header_h + (summary_h + 12 if summary_h else 0) + len(trades) * (row_h + row_gap) + footer_h + 12

    img = PILImage.new("RGB", (CARD_WIDTH, total_h), BG_CANVAS)
    draw = ImageDraw.Draw(img)

    # Header block
    draw.rounded_rectangle(
        [PADDING_X, 16, CARD_WIDTH - PADDING_X, 16 + header_h - 14],
        radius=12,
        fill=BG_HEADER,
        outline=BORDER_GOLD,
        width=1,
    )
    # Left gold accent bar
    draw.rounded_rectangle(
        [PADDING_X, 16, PADDING_X + 6, 16 + header_h - 14],
        radius=4,
        fill=BORDER_GOLD,
    )

    # Badges on top-right
    bx = CARD_WIDTH - PADDING_X - 16
    mw, _ = _draw_pill(
        draw,
        0,
        -100,
        mode_badge,
        f_badge,
        bg=(24, 52, 42),
        fg=TEXT_GREEN,
        border=(52, 168, 120),
    )
    sw, _ = _draw_pill(
        draw,
        0,
        -100,
        server_label,
        f_badge,
        bg=(48, 38, 18),
        fg=TEXT_GOLD,
        border=BORDER_GOLD,
    )
    _draw_pill(
        draw,
        bx - mw,
        28,
        mode_badge,
        f_badge,
        bg=(24, 52, 42),
        fg=TEXT_GREEN,
        border=(52, 168, 120),
    )
    _draw_pill(
        draw,
        bx - mw - 8 - sw,
        28,
        server_label,
        f_badge,
        bg=(48, 38, 18),
        fg=TEXT_GOLD,
        border=BORDER_GOLD,
    )

    title_max_w = max(200, bx - mw - sw - PADDING_X - 42)
    draw_title = title
    while len(draw_title) > 6 and _text_width(draw, draw_title, f_title) > title_max_w:
        draw_title = draw_title[:-2] + "…"
    _draw_vcenter(draw, PADDING_X + 20, 26, 36, draw_title, f_title, TEXT_GOLD)
    _draw_vcenter(draw, PADDING_X + 20, 68, 28, subtitle, f_sub, TEXT_MUTED)

    cur_y = 16 + header_h - 2
    if summary_line:
        draw.rounded_rectangle(
            [PADDING_X, cur_y, CARD_WIDTH - PADDING_X, cur_y + summary_h],
            radius=10,
            fill=(26, 31, 46),
            outline=BORDER_SUBTLE,
            width=1,
        )
        sum_text = summary_line
        max_sw = CARD_WIDTH - PADDING_X * 2 - 28
        while len(sum_text) > 10 and _text_width(draw, sum_text, f_summary) > max_sw:
            sum_text = sum_text[:-2] + "…"
        _draw_vcenter(draw, PADDING_X + 14, cur_y, summary_h, sum_text, f_summary, TEXT_GREEN)
        cur_y += summary_h + 12

    # Trade rows
    for trade in trades:
        item = trade.get("item") if isinstance(trade.get("item"), dict) else {}
        price = trade.get("price") if isinstance(trade.get("price"), dict) else {}
        _, r_label = rarity_badge(item, lang)
        title_col, border_col, pill_bg = RARITY_COLORS.get(r_label, RARITY_COLORS["普通"])

        cx0, cy0 = PADDING_X, cur_y
        cx1, cy1 = CARD_WIDTH - PADDING_X, cur_y + row_h
        draw.rounded_rectangle(
            [cx0, cy0, cx1, cy1],
            radius=11,
            fill=BG_CARD,
            outline=border_col,
            width=1,
        )
        draw.rounded_rectangle(
            [cx0, cy0 + 2, cx0 + 5, cy1 - 2],
            radius=3,
            fill=title_col,
        )

        # Icon box
        ix0, iy0 = cx0 + 16, cy0 + (row_h - ICON_BOX) // 2
        draw.rounded_rectangle(
            [ix0, iy0, ix0 + ICON_BOX, iy0 + ICON_BOX],
            radius=8,
            fill=BG_ICON,
            outline=BORDER_SUBTLE,
            width=1,
        )
        icon_url = str(item.get("icon", "") or "").strip()
        icon_bytes = icons.get(icon_url)
        if icon_bytes:
            try:
                with PILImage.open(io.BytesIO(icon_bytes)) as raw_icon:
                    rgba = raw_icon.convert("RGBA")
                    rgba.thumbnail((ICON_BOX - 10, ICON_BOX - 10))
                    ox = ix0 + (ICON_BOX - rgba.width) // 2
                    oy = iy0 + (ICON_BOX - rgba.height) // 2
                    img.paste(rgba, (ox, oy), rgba)
            except Exception:
                pass

        # Price pill on right
        amt = price.get("amount")
        cur = str(price.get("currency", "") or "").strip()
        if amt is not None and cur:
            p_main = f"{format_decimal_amount(amt)} {currency_name(cur, lang)}"
        else:
            p_main = "价格未提供" if lang == "zh-CN" else "價格未提供"

        p_sub = ""
        if amt is not None and cur and canonical_currency(cur) != "divine":
            div_est = rates.to_divine(amt, cur)
            if div_est is not None and div_est >= 0.01:
                d_lbl = "神圣石" if lang == "zh-CN" else "神聖石"
                p_sub = f"≈ {format_decimal_amount(round(div_est, 2))} {d_lbl}"

        pw_main = _text_width(draw, p_main, f_price)
        pw_sub = _text_width(draw, p_sub, f_price_sub) if p_sub else 0
        p_box_w = max(pw_main, pw_sub, 86) + 26
        p_box_h = 54 if p_sub else 38
        px0 = cx1 - 16 - p_box_w
        py0 = cy0 + (row_h - p_box_h) // 2
        draw.rounded_rectangle(
            [px0, py0, px0 + p_box_w, py0 + p_box_h],
            radius=8,
            fill=BG_PRICE,
            outline=BORDER_GOLD,
            width=1,
        )
        _draw_vcenter(draw, px0 + (p_box_w - pw_main) // 2, py0 + 3, 28, p_main, f_price, TEXT_GOLD)
        if p_sub:
            _draw_vcenter(
                draw, px0 + (p_box_w - pw_sub) // 2, py0 + 31, 18, p_sub, f_price_sub, (212, 190, 138)
            )

        # Rarity badge + Item Name
        rx0 = ix0 + ICON_BOX + 14
        rw, _ = _draw_pill(
            draw,
            rx0,
            cy0 + 18,
            r_label,
            f_badge,
            bg=pill_bg,
            fg=title_col,
            border=border_col,
            pad_x=8,
            pad_y=2,
        )
        name_x = rx0 + rw + 10
        item_title = localize_item_name(item, lang)
        max_nw = max(100, px0 - name_x - 14)
        while len(item_title) > 4 and _text_width(draw, item_title, f_item) > max_nw:
            item_title = item_title[:-2] + "…"
        _draw_vcenter(draw, name_x, cy0 + 14, 30, item_title, f_item, title_col)

        # Row 2: ilvl + corrupted + local trade time
        mx = rx0
        my = cy0 + 56
        if isinstance(item.get("ilvl"), int) and item["ilvl"] > 0:
            ilvl_lbl = f"物等 {item['ilvl']}"
            iw, _ = _draw_pill(
                draw,
                mx,
                my,
                ilvl_lbl,
                f_badge,
                bg=(34, 40, 56),
                fg=(188, 198, 218),
                pad_x=7,
                pad_y=2,
                radius=5,
            )
            mx += iw + 8
        if item.get("corrupted"):
            cor_lbl = "已腐化"
            cw, _ = _draw_pill(
                draw,
                mx,
                my,
                cor_lbl,
                f_badge,
                bg=(64, 22, 26),
                fg=(255, 118, 122),
                border=(168, 44, 52),
                pad_x=7,
                pad_y=2,
                radius=5,
            )
            mx += cw + 8
        when_text = f"成交时间：{format_local_time(trade.get('time'))}" if lang == "zh-CN" else f"成交時間：{format_local_time(trade.get('time'))}"
        avail_w = px0 - mx - 12
        if avail_w >= 50:
            if _text_width(draw, when_text, f_meta) > avail_w:
                when_text = format_local_time(trade.get("time"))
            if _text_width(draw, when_text, f_meta) <= avail_w:
                _draw_vcenter(draw, mx, my, 22, when_text, f_meta, TEXT_MUTED)

        cur_y += row_h + row_gap

    if hidden_count > 0:
        foot = (
            f"……另有 {hidden_count} 笔成交未展开，发送 /poe2交易历史 查看更多"
            if lang == "zh-CN"
            else f"……另有 {hidden_count} 筆成交未展開，發送 /poe2交易历史 查看更多"
        )
        _draw_vcenter(draw, PADDING_X + 6, cur_y, 28, foot, f_meta, TEXT_MUTED)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
