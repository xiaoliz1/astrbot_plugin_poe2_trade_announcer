"""Comprehensive unit & integration tests for astrbot_plugin_poe2_trade_announcer."""

from __future__ import annotations

import asyncio
import sys
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PLUGIN_DIR = Path(__file__).resolve().parent.parent
if str(PLUGIN_DIR.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR.parent))


def _install_stubs() -> None:
    if "aiohttp" not in sys.modules:
        aiohttp_mod = types.ModuleType("aiohttp")

        class _ClientTimeout:
            def __init__(self, total: float = 30) -> None:
                self.total = total

        class _ClientSession:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self.closed = False

            async def close(self) -> None:
                self.closed = True

        aiohttp_mod.ClientTimeout = _ClientTimeout
        aiohttp_mod.ClientSession = _ClientSession
        sys.modules["aiohttp"] = aiohttp_mod

    if "astrbot" not in sys.modules:
        astrbot = types.ModuleType("astrbot")
        api = types.ModuleType("astrbot.api")
        event_mod = types.ModuleType("astrbot.api.event")
        comp_mod = types.ModuleType("astrbot.api.message_components")
        star_mod = types.ModuleType("astrbot.api.star")
        web_mod = types.ModuleType("astrbot.api.web")

        class AstrBotConfig(dict):
            pass

        class Plain:
            def __init__(self, text: str) -> None:
                self.text = text

        class At:
            def __init__(self, qq: str = "", name: str = "") -> None:
                self.qq = qq
                self.name = name

        class Image:
            def __init__(self, source: Any) -> None:
                self.source = source

            @classmethod
            def fromURL(cls, url: str) -> "Image":
                return cls(url)

            @classmethod
            def fromBytes(cls, data: bytes) -> "Image":
                return cls(data)

            @classmethod
            def fromBase64(cls, b64: str) -> "Image":
                return cls(b64)

        class MessageChain:
            def __init__(self, chain: list[Any]) -> None:
                self.chain = chain

        class AstrMessageEvent:
            def __init__(
                self,
                message: str,
                umo: str = "qq:GroupMessage:10001",
                is_private: bool = False,
                platform_id: str = "qq",
                sender_id: str = "100001",
                sender_name: str = "小王",
            ) -> None:
                self._message = message
                self.unified_msg_origin = umo
                self._is_private = is_private
                self._platform_id = platform_id
                self._sender_id = sender_id
                self._sender_name = sender_name

            def get_message_str(self) -> str:
                return self._message

            def is_private_chat(self) -> bool:
                return self._is_private

            def get_platform_id(self) -> str:
                return self._platform_id

            def get_sender_id(self) -> str:
                return self._sender_id

            def get_sender_name(self) -> str:
                return self._sender_name

            def plain_result(self, text: str) -> str:
                return text

            def chain_result(self, chain: list[Any]) -> MessageChain:
                return MessageChain(chain)

        class _Filter:
            @staticmethod
            def command(_name: str):
                def decorator(fn):
                    return fn

                return decorator

        class Context:
            def __init__(self) -> None:
                self.sent: list[tuple[str, MessageChain]] = []
                self.registered_web_apis: list[tuple[str, Any, list[str], str]] = []

            async def send_message(self, umo: str, chain: MessageChain) -> bool:
                self.sent.append((umo, chain))
                return True

            def register_web_api(
                self, route: str, handler: Any, methods: list[str], desc: str
            ) -> None:
                self.registered_web_apis.append((route, handler, methods, desc))

        class Star:
            def __init__(self, context: Context) -> None:
                self.context = context
                self._kv: dict[str, Any] = {}
                self.put_calls: int = 0

            async def get_kv_data(self, key: str, default: Any = None) -> Any:
                return self._kv.get(key, default)

            async def put_kv_data(self, key: str, value: Any) -> None:
                self.put_calls += 1
                self._kv[key] = value

        def register(*_args: Any, **_kwargs: Any):
            def decorator(cls):
                return cls

            return decorator

        class _StubReq:
            def __init__(self) -> None:
                self._json: dict[str, Any] = {}
                self.query: dict[str, str] = {}

            async def json(self, default: Any = None) -> Any:
                return self._json if self._json is not None else default

        web_mod.request = _StubReq()
        web_mod.json_response = lambda data=None, *, status_code=200, **_kw: {
            "status_code": status_code,
            "body": data,
        }
        web_mod.error_response = lambda msg, *, status_code=400, data=None, **_kw: {
            "status_code": status_code,
            "body": {"status": "error", "message": msg, "data": data},
        }

        api.AstrBotConfig = AstrBotConfig
        event_mod.AstrMessageEvent = AstrMessageEvent
        event_mod.MessageChain = MessageChain
        event_mod.filter = _Filter
        comp_mod.At = At
        comp_mod.Image = Image
        comp_mod.Plain = Plain
        star_mod.Context = Context
        star_mod.Star = Star
        star_mod.register = register

        sys.modules["astrbot"] = astrbot
        sys.modules["astrbot.api"] = api
        sys.modules["astrbot.api.event"] = event_mod
        sys.modules["astrbot.api.message_components"] = comp_mod
        sys.modules["astrbot.api.star"] = star_mod
        sys.modules["astrbot.api.web"] = web_mod


_install_stubs()

from astrbot.api import AstrBotConfig  # noqa: E402
from astrbot.api.event import AstrMessageEvent  # noqa: E402
from astrbot.api.message_components import At  # noqa: E402
from astrbot.api.star import Context  # noqa: E402

from astrbot_plugin_poe2_trade_announcer.card_renderer import (  # noqa: E402
    render_trade_card_png,
)
from astrbot_plugin_poe2_trade_announcer.localization import (  # noqa: E402
    ExchangeRates,
    currency_name,
    format_local_time,
    localize_item_name,
    parse_price_threshold,
    trade_meets_threshold,
)
from astrbot_plugin_poe2_trade_announcer.main import Poe2TradeAnnouncer  # noqa: E402


def _make_trade(
    trade_id: str,
    *,
    name: str = "Headhunter",
    type_line: str = "Heavy Belt",
    rarity: str = "Unique",
    amount: float = 50,
    currency: str = "divine",
    when: str | None = None,
) -> dict[str, Any]:
    ts = when or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return {
        "id": trade_id,
        "time": ts,
        "price": {"amount": amount, "currency": currency},
        "item": {
            "id": trade_id,
            "name": name,
            "typeLine": type_line,
            "baseType": type_line,
            "rarity": rarity,
            "ilvl": 82,
            "corrupted": False,
        },
    }


class LocalizationAndCardTests(unittest.TestCase):
    def test_cookie_parsing_handles_multi_segment_header(self) -> None:
        # Bug #1 regression: full Cookie header where cf_clearance comes BEFORE POESESSID
        raw = "Cookie: cf_clearance=abc123; POESESSID=real_poe_sess_999; locale=en"
        self.assertEqual(
            Poe2TradeAnnouncer._sanitize_session_id(raw), "real_poe_sess_999"
        )
        self.assertEqual(
            Poe2TradeAnnouncer._sanitize_session_id("POESESSID=deadbeef"), "deadbeef"
        )
        self.assertEqual(Poe2TradeAnnouncer._sanitize_session_id("bad value with space"), "")

    def test_bilingual_localization_and_graceful_fallback(self) -> None:
        # Bug #6 regression: unmapped items/currencies fall back to real name, NOT "未收錄物品"
        hh_cn = localize_item_name(
            {"name": "Headhunter", "typeLine": "Heavy Belt", "baseType": "Heavy Belt", "rarity": "Unique"},
            "zh-CN",
        )
        self.assertEqual(hh_cn, "猎首 · 重革腰带")
        hh_tw = localize_item_name(
            {"name": "Headhunter", "typeLine": "Heavy Belt", "baseType": "Heavy Belt", "rarity": "Unique"},
            "zh-TW",
        )
        self.assertIn("獵首", hh_tw)

        waystone = localize_item_name({"typeLine": "Waystone (Tier 15)", "baseType": "Waystone (Tier 15)"}, "zh-CN")
        self.assertEqual(waystone, "引路石 (T15)")

        unknown_item = localize_item_name({"name": "", "typeLine": "Future Unreleased Relic", "baseType": "Future Unreleased Relic"}, "zh-CN")
        self.assertEqual(unknown_item, "Future Unreleased Relic")
        self.assertEqual(currency_name("future-orb", "zh-CN"), "future-orb")
        self.assertEqual(currency_name("divine", "zh-CN"), "神圣石")
        self.assertEqual(currency_name("divine", "zh-TW"), "神聖石")

        # Bug #7 regression: UTC timestamp formatted to local MM-DD HH:MM
        local_ts = format_local_time("2026-12-07T11:02:15Z")
        self.assertRegex(local_ts, r"^\d{2}-\d{2} \d{2}:\d{2}$")

    def test_price_threshold_and_png_card_rendering(self) -> None:
        self.assertEqual(parse_price_threshold("2.5d"), (2.5, "divine"))
        self.assertEqual(parse_price_threshold("80e"), (80.0, "exalted"))
        self.assertEqual(parse_price_threshold("0"), (0.0, "divine"))

        rates = ExchangeRates(divine_in_exalted=400.0, divine_in_chaos=10.0)
        cheap = _make_trade("t_cheap", amount=100, currency="exalted")
        big = _make_trade("t_big", amount=2, currency="divine")
        self.assertFalse(trade_meets_threshold(cheap, 1.0, "divine", rates))
        self.assertTrue(trade_meets_threshold(big, 1.0, "divine", rates))

        png = render_trade_card_png(
            title="小王 的 PoE2 成交通知",
            subtitle="国际服 · 赛季：Forbidden Rites · 共 2 笔",
            summary_line="合计：2 神圣石 + 100 崇高石（折合 ≈ 2.25 神圣石）",
            trades=[big, cheap],
            rates=rates,
            lang="zh-CN",
            server_label="国际服",
            mode_badge="成交推送",
        )
        assert png is not None
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))


class AnnouncerIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_bugs_fixed_and_new_commands_and_dashboard_api(self) -> None:
        ctx = Context()
        cfg = AstrBotConfig(
            {
                "monitor_enabled": True,
                "server_region": "international",
                "language": "zh-CN",
                "card_image_enabled": False,
                "poe2_session_id": "legacy_admin_sid",
            }
        )
        plugin = Poe2TradeAnnouncer(ctx, cfg)
        plugin._league_cache_name = "Forbidden Rites"
        plugin._league_cache_region = "international"
        plugin._league_cache_rates = ExchangeRates(divine_in_exalted=400.0, divine_in_chaos=10.0)
        plugin._league_cache_expires_at = 10**12

        try:
            await plugin._ensure_state_loaded()
            # Dashboard Web APIs registered!
            self.assertEqual(plugin._astrbot_web_api_count, 8)
            html_path = PLUGIN_DIR / "views" / "dashboard" / "index.html"
            html_text = html_path.read_text(encoding="utf-8")
            self.assertIn("/api/plugin/page/bridge-sdk.js", html_text)
            self.assertNotIn("confirm(", html_text)

            async def run_cmd(gen) -> str:
                return "\n".join([str(x) async for x in gen])

            # 1. Bind via full multi-cookie header in private chat (Bug #1 + Bug #3 wake)
            res = await run_cmd(
                plugin.set_session(
                    AstrMessageEvent(
                        "/poe2交易设置 Cookie: cf_clearance=xyz; POESESSID=user_sid_1",
                        umo="qq:FriendMessage:5001",
                        is_private=True,
                        sender_id="5001",
                        sender_name="阿明",
                    )
                )
            )
            self.assertIn("已安全绑定", res)
            self.assertEqual(plugin._user_states["qq:5001"]["session_id"], "user_sid_1")
            self.assertTrue(plugin._wake_event.is_set())

            # Subscribe in QQ group + Telegram group (Bug #9 non-QQ At check!)
            await run_cmd(
                plugin.subscribe(
                    AstrMessageEvent(
                        "/poe2交易订阅",
                        umo="qq:GroupMessage:8001",
                        sender_id="5001",
                        sender_name="阿明",
                    )
                )
            )
            plugin._user_states["qq:5001"]["subscribers"].append("telegram:GroupMessage:9001")

            # Set personal threshold >= 1d (Feature #5)
            th_res = await run_cmd(
                plugin.set_threshold(
                    AstrMessageEvent(
                        "/poe2交易门槛 1d",
                        umo="qq:GroupMessage:8001",
                        sender_id="5001",
                        sender_name="阿明",
                    )
                )
            )
            self.assertIn("1 神圣石", th_res)

            rates = ExchangeRates(divine_in_exalted=400.0, divine_in_chaos=10.0)
            # Baseline snapshot -> 0 pushes, single KV write (Bug #9)
            t0 = _make_trade("t0", amount=10, currency="divine")
            writes_before = plugin.put_calls
            await plugin._record_snapshot("qq:5001", "user_sid_1", "Forbidden Rites", [t0], rates)
            self.assertEqual(plugin.put_calls - writes_before, 1)
            self.assertEqual(len(ctx.sent), 0)

            # New snapshot: 1 cheap (50e < 1d filtered out!) + 1 expensive (5d passes!)
            t_cheap = _make_trade("t_cheap", amount=50, currency="exalted")
            t_big = _make_trade("t_big", amount=5, currency="divine")
            await plugin._record_snapshot(
                "qq:5001", "user_sid_1", "Forbidden Rites", [t_big, t_cheap, t0], rates
            )
            self.assertEqual(len(ctx.sent), 2)
            by_umo = {u: ch for u, ch in ctx.sent}
            # QQ group gets At(qq="5001"), Telegram group does NOT get QQ At!
            self.assertTrue(any(isinstance(c, At) for c in by_umo["qq:GroupMessage:8001"].chain))
            self.assertFalse(any(isinstance(c, At) for c in by_umo["telegram:GroupMessage:9001"].chain))
            qq_text = "".join(getattr(c, "text", "") for c in by_umo["qq:GroupMessage:8001"].chain)
            self.assertIn("5 神圣石", qq_text)
            self.assertNotIn("50 崇高石", qq_text)

            # Bug #8: Legacy admin account keeps "管理员账号" label
            plugin._legacy_state["subscribers"] = ["qq:GroupMessage:7777"]
            await plugin._record_snapshot(None, "legacy_admin_sid", "Forbidden Rites", [t0], rates)
            ctx.sent.clear()
            await plugin._record_snapshot(None, "legacy_admin_sid", "Forbidden Rites", [t_big, t0], rates)
            leg_text = "".join(getattr(c, "text", "") for c in ctx.sent[0][1].chain)
            self.assertIn("管理员账号", leg_text)

            # Bug #5: Single transient 403 does NOT pause; 2nd consecutive 403 pauses & notifies!
            ctx.sent.clear()
            await plugin._handle_auth_rejection("qq:5001", "user_sid_1", 403, immediate=False)
            self.assertFalse(plugin._user_states["qq:5001"]["session_invalid"])
            self.assertEqual(len(ctx.sent), 0)
            await plugin._handle_auth_rejection("qq:5001", "user_sid_1", 403, immediate=False)
            self.assertTrue(plugin._user_states["qq:5001"]["session_invalid"])
            self.assertEqual(len(ctx.sent), 1)

            # Bug #4: Refreshing expired session preserves trade_history & seen_trade_ids!
            ref_res = await run_cmd(
                plugin.set_session(
                    AstrMessageEvent(
                        "/poe2交易设置 user_sid_2_refreshed",
                        umo="qq:FriendMessage:5001",
                        is_private=True,
                        sender_id="5001",
                        sender_name="阿明",
                    )
                )
            )
            self.assertIn("已保留你的历史成交", ref_res)
            self.assertEqual(len(plugin._user_states["qq:5001"]["trade_history"]), 3)
            self.assertTrue(plugin._user_states["qq:5001"]["pending_session_verify"])

            # Feature #2: /poe2交易统计
            stat_out = await run_cmd(
                plugin.stats(
                    AstrMessageEvent(
                        "/poe2交易统计 全部",
                        umo="qq:GroupMessage:8001",
                        sender_id="5001",
                        sender_name="阿明",
                    )
                )
            )
            self.assertIn("成交笔数：3 笔", stat_out)
            self.assertIn("15 神圣石", stat_out)

            # Dashboard Web API: overview, accounts (masked!), trades sorting, threshold update
            ov = await plugin._admin_service.get_overview()
            self.assertEqual(ov["total_accounts"], 2)
            self.assertGreater(ov["total_divine"], 0)

            accts = await plugin._admin_service.list_accounts()
            self.assertNotIn("user_sid_2_refreshed", str(accts))

            trades_desc = await plugin._admin_service.get_trades(
                account="qq:5001", sort="price_desc"
            )
            self.assertEqual([x["id"] for x in trades_desc["items"]], ["t0", "t_big", "t_cheap"])

            trades_div = await plugin._admin_service.get_trades(
                account="qq:5001", currency="divine"
            )
            self.assertEqual(len(trades_div["items"]), 2)

            await plugin._admin_service.set_account_threshold(
                {"account_key": "qq:5001", "threshold": "2d"}
            )
            self.assertEqual(plugin._user_states["qq:5001"]["min_price_amount"], 2.0)
        finally:
            await plugin.terminate()


if __name__ == "__main__":
    unittest.main()
