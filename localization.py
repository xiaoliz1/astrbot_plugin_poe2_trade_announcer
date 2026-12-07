"""Bilingual (Simplified & Traditional Chinese) localization, rates, and price helpers."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("astrbot_plugin_poe2_trade_announcer.localization")


def item_name_key(value: str) -> str:
    return "".join(ch.casefold() for ch in str(value or "") if ch.isalnum())


def normalize_lang(raw: Any) -> str:
    val = str(raw or "").strip().casefold()
    if val in {"zh-tw", "zh_tw", "tw", "hant", "tc", "繁体", "繁體"}:
        return "zh-TW"
    return "zh-CN"


def normalize_region(raw: Any) -> str:
    val = str(raw or "").strip().casefold()
    if val in {"cn", "qq", "tencent", "china", "国服", "國服", "腾讯", "騰訊"}:
        return "cn"
    return "international"


def server_http_base(region: str) -> str:
    return (
        "https://poe.game.qq.com"
        if normalize_region(region) == "cn"
        else "https://www.pathofexile.com"
    )


def region_label(region: str, lang: str = "zh-CN") -> str:
    is_cn = normalize_region(region) == "cn"
    if normalize_lang(lang) == "zh-TW":
        return "國服" if is_cn else "國際服"
    return "国服" if is_cn else "国际服"


def _load_json_items(filename: str) -> dict[str, str]:
    path = Path(__file__).with_name(filename)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        LOGGER.exception("读取物品名称表 %s 失败", filename)
        return {}
    rows = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(rows, dict):
        return {}
    return {
        str(k): str(v).strip()
        for k, v in rows.items()
        if k and isinstance(v, str) and v.strip()
    }


SIMPLIFIED_ITEM_NAMES: dict[str, str] = _load_json_items("item_names_zh.json")
TRADITIONAL_ITEM_NAMES: dict[str, str] = _load_json_items("traditional_item_names.json")

CURRENCY_CANONICAL_MAP: dict[str, str] = {
    "d": "divine",
    "div": "divine",
    "divine": "divine",
    "divineorb": "divine",
    "神圣": "divine",
    "神圣石": "divine",
    "神聖": "divine",
    "神聖石": "divine",
    "e": "exalted",
    "ex": "exalted",
    "exa": "exalted",
    "exalt": "exalted",
    "exalted": "exalted",
    "exaltedorb": "exalted",
    "崇高": "exalted",
    "崇高石": "exalted",
    "c": "chaos",
    "chaos": "chaos",
    "chaosorb": "chaos",
    "混沌": "chaos",
    "混沌石": "chaos",
    "m": "mirror",
    "mir": "mirror",
    "mirror": "mirror",
    "mirrorofkalandra": "mirror",
    "魔镜": "mirror",
    "镜子": "mirror",
    "魔鏡": "mirror",
    "鏡子": "mirror",
    "annul": "annul",
    "annulment": "annul",
    "annulmentorb": "annul",
    "orbofannulment": "annul",
    "剥离": "annul",
    "剥离石": "annul",
    "剝離": "annul",
    "剝離石": "annul",
    "regal": "regal",
    "regalorb": "regal",
    "富豪": "regal",
    "富豪石": "regal",
    "vaal": "vaal",
    "vaalorb": "vaal",
    "瓦尔": "vaal",
    "瓦尔宝珠": "vaal",
    "瓦爾": "vaal",
    "瓦爾寶珠": "vaal",
    "alch": "alch",
    "alchemy": "alch",
    "orbofalchemy": "alch",
    "点金": "alch",
    "点金石": "alch",
    "點金": "alch",
    "點金石": "alch",
    "chance": "chance",
    "orbofchance": "chance",
    "机会石": "chance",
    "機會石": "chance",
}

CURRENCY_DISPLAY_ZH_CN: dict[str, str] = {
    "divine": "神圣石",
    "exalted": "崇高石",
    "chaos": "混沌石",
    "mirror": "卡兰德的魔镜",
    "annul": "剥离石",
    "regal": "富豪石",
    "vaal": "瓦尔宝珠",
    "alch": "点金石",
    "chance": "机会石",
}

CURRENCY_DISPLAY_ZH_TW: dict[str, str] = {
    "divine": "神聖石",
    "exalted": "崇高石",
    "chaos": "混沌石",
    "mirror": "卡蘭德的魔鏡",
    "annul": "剝離石",
    "regal": "富豪石",
    "vaal": "瓦爾寶珠",
    "alch": "點金石",
    "chance": "機會石",
}

_WAYSTONE_RE = re.compile(r"^Waystone\s*\(Tier\s*(\d+)\)$", re.IGNORECASE)
_UNCUT_GEM_RE = re.compile(
    r"^Uncut\s+(Skill|Spirit|Support)\s+Gem(?:\s*\(Level\s*(\d+)\))?$",
    re.IGNORECASE,
)
_PRICE_INPUT_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([^\d\s]*)\s*$")
_HAS_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def canonical_currency(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    key = item_name_key(text)
    return CURRENCY_CANONICAL_MAP.get(key) or CURRENCY_CANONICAL_MAP.get(text.casefold()) or key


def currency_name(raw: str, lang: str = "zh-CN") -> str:
    """Translate currency code/name cleanly; preserve original string when unmapped."""
    text = str(raw or "").strip()
    if not text:
        return "未知通货" if normalize_lang(lang) == "zh-CN" else "未知通貨"
    canon = canonical_currency(text)
    if normalize_lang(lang) == "zh-TW":
        if canon in CURRENCY_DISPLAY_ZH_TW:
            return CURRENCY_DISPLAY_ZH_TW[canon]
        mapped = TRADITIONAL_ITEM_NAMES.get(item_name_key(text))
        if mapped:
            return mapped
        return text
    if canon in CURRENCY_DISPLAY_ZH_CN:
        return CURRENCY_DISPLAY_ZH_CN[canon]
    mapped = SIMPLIFIED_ITEM_NAMES.get(item_name_key(text))
    if mapped:
        return mapped
    return text


def format_decimal_amount(value: float | Decimal | int) -> str:
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return str(value)
    if not dec.is_finite():
        return str(value)
    text = format(dec.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _lookup_item_table(text: str, lang: str) -> str:
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""
    if _HAS_CJK_RE.search(cleaned):
        return cleaned

    m_way = _WAYSTONE_RE.match(cleaned)
    if m_way:
        return f"引路石 (T{m_way.group(1)})"

    m_gem = _UNCUT_GEM_RE.match(cleaned)
    if m_gem:
        kind = m_gem.group(1).casefold()
        is_tw = normalize_lang(lang) == "zh-TW"
        kind_map = (
            {"skill": "技能寶石", "spirit": "精魂寶石", "support": "輔助寶石"}
            if is_tw
            else {"skill": "技能宝石", "spirit": "精魂宝石", "support": "辅助宝石"}
        )
        prefix = "未切割"
        lvl = f" (Lv.{m_gem.group(2)})" if m_gem.group(2) else ""
        return f"{prefix}{kind_map.get(kind, kind)}{lvl}"

    table = TRADITIONAL_ITEM_NAMES if normalize_lang(lang) == "zh-TW" else SIMPLIFIED_ITEM_NAMES
    alt_table = SIMPLIFIED_ITEM_NAMES if normalize_lang(lang) == "zh-TW" else TRADITIONAL_ITEM_NAMES
    key = item_name_key(cleaned)
    if key in table:
        return table[key]
    # Also strip "Superior " / "Exceptional " quality prefixes if present.
    for prefix in ("Superior ", "Exceptional ", "Anomalous ", "Divergent ", "Phantasmal "):
        if cleaned.startswith(prefix):
            sub_key = item_name_key(cleaned[len(prefix) :])
            if sub_key in table:
                return table[sub_key]
    if key in alt_table:
        return alt_table[key]
    return ""


def localize_item_name(item: dict[str, Any], lang: str = "zh-CN") -> str:
    """Return localized item name, falling back gracefully to original English if unmapped."""
    if not isinstance(item, dict):
        return "未知物品"
    name = str(item.get("name", "") or "").strip()
    type_line = str(item.get("typeLine", "") or "").strip()
    base_type = str(item.get("baseType", "") or "").strip()
    rarity = str(item.get("rarity", "") or "").strip().casefold()

    # Unique items: show both unique name and base type (e.g. "猎首 · 重革腰带")
    if name and rarity in {"unique", "传奇", "傳奇", "relic", "遗产", "遺產"}:
        name_loc = _lookup_item_table(name, lang) or name
        base_loc = _lookup_item_table(base_type or type_line, lang) or (base_type or type_line)
        if base_loc and base_loc.casefold() != name_loc.casefold():
            return f"{name_loc} · {base_loc}"
        return name_loc

    # Rare/Magic items: prefer clean baseType so English affix prefixes don't break lookup
    if base_type:
        base_loc = _lookup_item_table(base_type, lang)
        if base_loc:
            if name and _HAS_CJK_RE.search(name) and name != base_loc:
                return f"{name} · {base_loc}"
            return base_loc

    for candidate in (name, type_line, base_type):
        if not candidate:
            continue
        loc = _lookup_item_table(candidate, lang)
        if loc:
            return loc

    # Graceful fallback: show real name/baseType rather than "未收錄物品"
    if name and (base_type or type_line) and name.casefold() != (base_type or type_line).casefold():
        return f"{name} · {base_type or type_line}"
    return name or base_type or type_line or "未知物品"


def rarity_badge(item: dict[str, Any], lang: str = "zh-CN") -> tuple[str, str]:
    raw = str((item or {}).get("rarity", "") or "").strip().casefold()
    frame = (item or {}).get("frameType")
    is_tw = normalize_lang(lang) == "zh-TW"

    if raw in {"unique", "传奇", "傳奇", "relic"} or frame in {3, 9}:
        return "🟠", "傳奇" if is_tw else "传奇"
    if raw in {"rare", "稀有"} or frame == 2:
        return "🟡", "稀有"
    if raw in {"magic", "魔法"} or frame == 1:
        return "🔵", "魔法"
    if raw in {"gem", "宝石", "寶石"} or frame == 4:
        return "💎", "寶石" if is_tw else "宝石"
    if raw in {"currency", "通货", "通貨"} or frame == 5:
        return "🪙", "通貨" if is_tw else "通货"
    return "⚪", "普通"


def format_local_time(raw_time: Any) -> str:
    """Convert UTC ISO-8601 timestamp into local ``MM-DD HH:MM``."""
    text = str(raw_time or "").strip()
    if not text:
        return "时间未知"
    try:
        normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone().strftime("%m-%d %H:%M")
    except ValueError:
        return text[:16]


def parse_trade_datetime(raw_time: Any) -> datetime | None:
    text = str(raw_time or "").strip()
    if not text:
        return None
    try:
        normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone()
    except ValueError:
        return None


@dataclass
class ExchangeRates:
    """Live PoE2 currency exchange rates relative to Divine Orb."""

    divine_in_exalted: float = 0.0
    divine_in_chaos: float = 0.0

    def to_divine(self, amount: float | Decimal | None, currency: str) -> float | None:
        if amount is None:
            return None
        try:
            famt = float(amount)
        except (TypeError, ValueError):
            return None
        if famt < 0:
            return None
        canon = canonical_currency(currency)
        if canon == "divine":
            return famt
        if canon == "exalted" and self.divine_in_exalted > 0:
            return famt / self.divine_in_exalted
        if canon == "chaos" and self.divine_in_chaos > 0:
            return famt / self.divine_in_chaos
        return None


def parse_price_threshold(raw: str) -> tuple[float, str] | None:
    """Parse user threshold input such as ``1d``, ``50e``, ``20c``, ``0``."""
    text = str(raw or "").strip()
    if not text:
        return None
    if text.casefold() in {"0", "off", "none", "all", "不限", "无", "無", "关闭", "關閉"}:
        return 0.0, "divine"
    m = _PRICE_INPUT_RE.match(text)
    if not m:
        return None
    try:
        amt = float(m.group(1))
    except ValueError:
        return None
    if amt < 0:
        return None
    if amt == 0:
        return 0.0, "divine"
    unit = m.group(2).strip()
    if not unit:
        return amt, "divine"
    canon = canonical_currency(unit)
    if canon in {"divine", "exalted", "chaos"}:
        return amt, canon
    return None


def format_threshold(amount: float, currency: str, lang: str = "zh-CN") -> str:
    if amount <= 0:
        return "不限（全部推送）" if normalize_lang(lang) == "zh-CN" else "不限（全部推送）"
    return f"≥ {format_decimal_amount(amount)} {currency_name(currency, lang)}"


def trade_meets_threshold(
    trade: dict[str, Any],
    min_amount: float,
    min_currency: str,
    rates: ExchangeRates,
) -> bool:
    if min_amount <= 0:
        return True
    price = trade.get("price") if isinstance(trade.get("price"), dict) else {}
    raw_amt = price.get("amount")
    raw_cur = str(price.get("currency", "") or "").strip()
    if raw_amt is None or not raw_cur:
        return False
    try:
        amt = float(raw_amt)
    except (TypeError, ValueError):
        return False

    t_canon = canonical_currency(raw_cur)
    m_canon = canonical_currency(min_currency)
    if t_canon and t_canon == m_canon:
        return amt >= min_amount

    if m_canon == "divine" and t_canon == "mirror":
        return True

    t_div = rates.to_divine(amt, raw_cur)
    m_div = rates.to_divine(min_amount, min_currency)
    if t_div is not None and m_div is not None:
        return t_div >= m_div
    return False
