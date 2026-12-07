"""AstrBot PoE2 Trade Announcer — multi-user isolated trade history monitor (v0.3.0)."""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import json
import logging
import time
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote

import aiohttp
from astrbot.api import AstrBotConfig
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import At, Image, Plain
from astrbot.api.star import Context, Star, register

from .admin_api import TradeAdminService, register_astrbot_web_apis
from .card_renderer import ensure_cjk_font_available, render_trade_card_png
from .localization import (
    ExchangeRates,
    canonical_currency,
    currency_name,
    format_decimal_amount,
    format_local_time,
    format_threshold,
    localize_item_name,
    normalize_lang,
    normalize_region,
    parse_price_threshold,
    parse_trade_datetime,
    region_label,
    server_http_base,
    trade_meets_threshold,
)

LOGGER = logging.getLogger("astrbot_plugin_poe2_trade_announcer")

TRADE_HISTORY_LIMIT = 200
SEEN_TRADE_LIMIT = 5000
SCOUT_LEAGUES_URL = "https://api.poe2scout.com/poe2/Leagues"
LEAGUE_CACHE_SECONDS = 300.0
SCOUT_MAX_JSON_BYTES = 2_000_000
TRADE_DETAIL_LIMIT = 5
INTER_ACCOUNT_POLL_DELAY = 2.5
MANUAL_CHECK_COOLDOWN_SECONDS = 60.0
QQ_PLATFORM_KEYWORDS = ("qq", "aiocqhttp", "onebot", "napcat", "lagrange")


@register(
    "astrbot_plugin_poe2_trade_announcer",
    "xiaoliz1",
    "PoE2 交易提醒",
    "0.3.0",
)
class Poe2TradeAnnouncer(Star):
    """Poll separate PoE2 trade histories for users who explicitly subscribe."""

    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.config = config
        self._state_lock = asyncio.Lock()
        self._league_cache_lock = asyncio.Lock()
        self._wake_event = asyncio.Event()
        self._state_loaded = False

        self._legacy_state = self._new_account_state()
        self._user_states: dict[str, dict[str, Any]] = {}
        self._next_poll_at: dict[str, float] = {}
        self._manual_check_at: dict[str, float] = {}
        self._rate_limit_until: float = 0.0
        self._icon_cache: dict[str, bytes] = {}

        self._http_session: aiohttp.ClientSession | None = None
        self._http_loop: asyncio.AbstractEventLoop | None = None

        self._league_cache_name = ""
        self._league_cache_region = ""
        self._league_cache_rates = ExchangeRates()
        self._league_cache_expires_at = 0.0
        self._league_discovery_error: str | None = None

        self._admin_service = TradeAdminService(self)
        self._astrbot_web_api_count = register_astrbot_web_apis(
            context, self._admin_service
        )

        self._poll_task: asyncio.Task[None] | None = asyncio.create_task(
            self._poll_loop()
        )

    async def terminate(self) -> None:
        """Stop the polling loop and close shared aiohttp session cleanly."""
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
            await asyncio.gather(self._poll_task, return_exceptions=True)
        await self._close_http_session()

    async def _ensure_http_session(self) -> aiohttp.ClientSession:
        loop = asyncio.get_running_loop()
        if (
            self._http_session is None
            or self._http_session.closed
            or self._http_loop is not loop
        ):
            timeout = aiohttp.ClientTimeout(total=30)
            self._http_session = aiohttp.ClientSession(timeout=timeout)
            self._http_loop = loop
        return self._http_session

    async def _close_http_session(self) -> None:
        if self._http_session and not self._http_session.closed:
            await self._http_session.close()
        self._http_session = None
        self._http_loop = None

    def _trigger_wake(self, account_key: str | None = None) -> None:
        if account_key is not None:
            self._next_poll_at[account_key] = 0.0
        else:
            self._next_poll_at["__legacy__"] = 0.0
        self._wake_event.set()

    # ------------------------------------------------------------------
    # Config helpers
    # ------------------------------------------------------------------

    def _enabled(self) -> bool:
        value = self.config.get("monitor_enabled", False)
        if isinstance(value, str):
            return value.strip().casefold() in {"1", "true", "yes", "on", "是"}
        return bool(value)

    def _region(self) -> str:
        return normalize_region(self.config.get("server_region", "international"))

    def _lang(self) -> str:
        return normalize_lang(self.config.get("language", "zh-CN"))

    def _proxy_url(self) -> str:
        return str(self.config.get("proxy_url", "") or "").strip()

    def _proxy_kwargs(self) -> dict[str, Any]:
        proxy = self._proxy_url()
        return {"proxy": proxy} if proxy else {}

    def _league_override(self) -> str:
        return str(self.config.get("league_override", "") or "").strip()

    def _cn_rate(self) -> float:
        try:
            return max(0.0, float(self.config.get("cn_divine_exalted_rate", 0.0) or 0.0))
        except (TypeError, ValueError):
            return 0.0

    def _default_min_divine(self) -> float:
        try:
            return max(0.0, float(self.config.get("default_min_price_divine", 0.0) or 0.0))
        except (TypeError, ValueError):
            return 0.0

    def _card_image_enabled(self) -> bool:
        value = self.config.get("card_image_enabled", True)
        if isinstance(value, str):
            return value.strip().casefold() in {"1", "true", "yes", "on", "是"}
        return bool(value)

    def _card_font_path(self) -> str:
        return str(self.config.get("card_font_path", "") or "").strip()

    def _session_id(self) -> str:
        """Read the optional legacy administrator session configured in WebUI."""
        return self._sanitize_session_id(
            str(self.config.get("poe2_session_id", "") or "")
        )

    def _poll_interval_seconds(self) -> int:
        try:
            minutes = int(self.config.get("poll_interval_minutes", 15))
        except (TypeError, ValueError):
            minutes = 15
        return max(5, min(60, minutes)) * 60

    # ------------------------------------------------------------------
    # State persistence
    # ------------------------------------------------------------------

    @staticmethod
    def _new_account_state() -> dict[str, Any]:
        return {
            "session_id": "",
            "private_umo": "",
            "owner_name": "",
            "league_name": "",
            "subscribers": [],
            "seen_trade_ids": [],
            "trade_history": [],
            "baseline_ready": False,
            "pending_session_verify": False,
            "session_invalid": False,
            "invalid_session_fingerprint": "",
            "consecutive_403_count": 0,
            "min_price_amount": 0.0,
            "min_price_currency": "divine",
            "last_success_at": None,
            "last_error": None,
        }

    @classmethod
    def _load_account_state(
        cls, payload: Any, include_session_id: bool
    ) -> dict[str, Any]:
        state = cls._new_account_state()
        if not isinstance(payload, dict):
            return state
        if include_session_id:
            state["session_id"] = cls._sanitize_session_id(
                str(payload.get("session_id", "") or "")
            )
        state["private_umo"] = str(payload.get("private_umo", "") or "").strip()
        state["owner_name"] = str(payload.get("owner_name", "") or "").strip()
        state["league_name"] = str(payload.get("league_name", "") or "").strip()
        subscribers = payload.get("subscribers", [])
        if isinstance(subscribers, list):
            state["subscribers"] = sorted(
                {str(umo).strip() for umo in subscribers if str(umo).strip()}
            )
        ids = payload.get("seen_trade_ids", [])
        if isinstance(ids, list):
            state["seen_trade_ids"] = [str(value) for value in ids if value][
                :SEEN_TRADE_LIMIT
            ]
        trades = payload.get("trade_history", [])
        if isinstance(trades, list):
            state["trade_history"] = [
                trade for trade in trades if isinstance(trade, dict)
            ][:TRADE_HISTORY_LIMIT]
        state["baseline_ready"] = bool(payload.get("baseline_ready"))
        state["pending_session_verify"] = bool(payload.get("pending_session_verify"))
        state["session_invalid"] = bool(payload.get("session_invalid"))
        state["invalid_session_fingerprint"] = str(
            payload.get("invalid_session_fingerprint", "") or ""
        ).strip()
        try:
            state["consecutive_403_count"] = max(
                0, int(payload.get("consecutive_403_count", 0) or 0)
            )
        except (TypeError, ValueError):
            state["consecutive_403_count"] = 0
        try:
            state["min_price_amount"] = max(
                0.0, float(payload.get("min_price_amount", 0.0) or 0.0)
            )
        except (TypeError, ValueError):
            state["min_price_amount"] = 0.0
        min_cur = canonical_currency(str(payload.get("min_price_currency", "divine")))
        state["min_price_currency"] = (
            min_cur if min_cur in {"divine", "exalted", "chaos"} else "divine"
        )
        last_success = payload.get("last_success_at")
        state["last_success_at"] = str(last_success) if last_success else None
        last_error = payload.get("last_error")
        state["last_error"] = str(last_error) if last_error else None
        return state

    @staticmethod
    def _serialize_account_state(
        state: dict[str, Any], include_session_id: bool
    ) -> dict[str, Any]:
        payload = {
            "private_umo": state.get("private_umo", ""),
            "owner_name": state.get("owner_name", ""),
            "league_name": state.get("league_name", ""),
            "subscribers": sorted(set(state.get("subscribers", []))),
            "seen_trade_ids": state.get("seen_trade_ids", [])[:SEEN_TRADE_LIMIT],
            "trade_history": state.get("trade_history", [])[:TRADE_HISTORY_LIMIT],
            "baseline_ready": bool(state.get("baseline_ready")),
            "pending_session_verify": bool(state.get("pending_session_verify")),
            "session_invalid": bool(state.get("session_invalid")),
            "invalid_session_fingerprint": state.get(
                "invalid_session_fingerprint", ""
            ),
            "consecutive_403_count": int(state.get("consecutive_403_count", 0) or 0),
            "min_price_amount": float(state.get("min_price_amount", 0.0) or 0.0),
            "min_price_currency": state.get("min_price_currency", "divine") or "divine",
            "last_success_at": state.get("last_success_at"),
            "last_error": state.get("last_error"),
        }
        if include_session_id:
            payload["session_id"] = state.get("session_id", "")
        return payload

    async def _ensure_state_loaded(self) -> None:
        if self._state_loaded:
            return
        async with self._state_lock:
            if self._state_loaded:
                return
            try:
                saved_subscribers = await self.get_kv_data("subscribers", [])
                if isinstance(saved_subscribers, list):
                    self._legacy_state["subscribers"] = sorted(
                        {
                            str(umo).strip()
                            for umo in saved_subscribers
                            if str(umo).strip()
                        }
                    )

                saved_state = await self.get_kv_data("trade_state", {})
                if isinstance(saved_state, dict):
                    legacy_trade_state = self._load_account_state(
                        saved_state, include_session_id=False
                    )
                    if "subscribers" not in saved_state:
                        legacy_trade_state["subscribers"] = self._legacy_state[
                            "subscribers"
                        ]
                    self._legacy_state.update(legacy_trade_state)

                saved_users = await self.get_kv_data("user_trade_states", {})
                if isinstance(saved_users, dict):
                    self._user_states = {
                        str(account_key): self._load_account_state(
                            state, include_session_id=True
                        )
                        for account_key, state in saved_users.items()
                        if str(account_key).strip() and isinstance(state, dict)
                    }
            except Exception:
                LOGGER.exception("读取交易提醒持久化状态失败")
            finally:
                self._state_loaded = True

    async def _save_legacy_state_locked(self) -> bool:
        try:
            state = self._serialize_account_state(
                self._legacy_state, include_session_id=False
            )
            await self.put_kv_data("subscribers", state["subscribers"])
            await self.put_kv_data("trade_state", state)
        except Exception:
            LOGGER.exception("保存旧版管理员交易提醒持久化状态失败")
            return False
        return True

    async def _save_user_states_locked(self) -> bool:
        try:
            payload = {
                account_key: self._serialize_account_state(
                    state, include_session_id=True
                )
                for account_key, state in self._user_states.items()
            }
            await self.put_kv_data("user_trade_states", payload)
        except Exception:
            LOGGER.exception("保存用户交易提醒状态失败")
            return False
        return True

    # ------------------------------------------------------------------
    # League & exchange rate discovery (Poe2Scout + GGG/QQ official fallback)
    # ------------------------------------------------------------------

    async def _resolved_league_and_rates(
        self, *, force_refresh: bool = False
    ) -> tuple[str, ExchangeRates]:
        region = self._region()
        override = self._league_override()
        now = time.monotonic()

        if (
            not force_refresh
            and self._league_cache_name
            and self._league_cache_region == region
            and now < self._league_cache_expires_at
            and (not override or self._league_cache_name == override)
        ):
            if region == "cn" and self._cn_rate() > 0:
                self._league_cache_rates.divine_in_exalted = self._cn_rate()
            return self._league_cache_name, self._league_cache_rates

        async with self._league_cache_lock:
            now = time.monotonic()
            if (
                not force_refresh
                and self._league_cache_name
                and self._league_cache_region == region
                and now < self._league_cache_expires_at
                and (not override or self._league_cache_name == override)
            ):
                if region == "cn" and self._cn_rate() > 0:
                    self._league_cache_rates.divine_in_exalted = self._cn_rate()
                return self._league_cache_name, self._league_cache_rates

            league_name = override
            rates = ExchangeRates(
                divine_in_exalted=self._cn_rate() if region == "cn" else 0.0
            )
            err_msg: str | None = None
            headers = {
                "Accept": "application/json",
                "User-Agent": "AstrBotPoE2TradeAnnouncer/0.3.0",
            }
            session = await self._ensure_http_session()

            if region == "cn":
                if not league_name:
                    try:
                        async with session.get(
                            f"{server_http_base('cn')}/api/trade2/data/leagues",
                            headers=headers,
                            **self._proxy_kwargs(),
                        ) as resp:
                            if resp.status != 200:
                                raise RuntimeError(f"国服赛季接口 HTTP {resp.status}")
                            payload = await resp.json(content_type=None)
                        rows = payload.get("result") if isinstance(payload, dict) else None
                        if isinstance(rows, list):
                            poe2_leagues = [
                                str(r.get("id", "")).strip()
                                for r in rows
                                if isinstance(r, dict)
                                and str(r.get("realm", "")).lower() == "poe2"
                                and str(r.get("id", "")).strip()
                            ]
                            league_name = next(
                                (n for n in poe2_leagues if "专家" not in n and n != "永久"),
                                poe2_leagues[0] if poe2_leagues else "",
                            )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        err_msg = str(exc).replace("\n", " ")[:200]
                        LOGGER.warning("国服赛季列表获取失败：%s", err_msg)
            else:
                # 1. Try Poe2Scout for current league + live exchange rates
                try:
                    async with session.get(
                        SCOUT_LEAGUES_URL,
                        headers=headers,
                        **self._proxy_kwargs(),
                    ) as resp:
                        if resp.status != 200:
                            raise RuntimeError(f"Poe2Scout HTTP {resp.status}")
                        body = await resp.content.read(SCOUT_MAX_JSON_BYTES + 1)
                        if len(body) > SCOUT_MAX_JSON_BYTES:
                            raise ValueError("Poe2Scout 响应超过大小限制")
                        payload = json.loads(body)
                    if not isinstance(payload, list):
                        raise ValueError("Poe2Scout 赛季数据格式不正确")

                    matched = None
                    if override:
                        matched = next(
                            (
                                item
                                for item in payload
                                if isinstance(item, dict)
                                and str(item.get("Value", "")).casefold()
                                == override.casefold()
                            ),
                            None,
                        )
                    if matched is None:
                        matched = next(
                            (
                                item
                                for item in payload
                                if isinstance(item, dict) and item.get("IsCurrent") is True
                            ),
                            None,
                        )
                    if matched is not None:
                        val = str(matched.get("Value", "") or "").strip()
                        if not league_name and 0 < len(val) <= 100:
                            league_name = val
                        try:
                            div_ex = float(matched.get("DivinePrice") or 0.0)
                            if div_ex > 0:
                                rates.divine_in_exalted = div_ex
                        except (TypeError, ValueError):
                            pass
                        try:
                            div_ch = float(matched.get("ChaosDivinePrice") or 0.0)
                            if div_ch > 0:
                                rates.divine_in_chaos = div_ch
                        except (TypeError, ValueError):
                            pass
                    else:
                        err_msg = "Poe2Scout 未标记当前赛季"
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    err_msg = str(exc).replace("\n", " ")[:200]
                    LOGGER.warning("Poe2Scout 赛季与汇率获取失败：%s", err_msg)

                # 2. Fallback to GGG official trade2 leagues endpoint if Poe2Scout failed
                if not league_name:
                    try:
                        async with session.get(
                            f"{server_http_base('international')}/api/trade2/data/leagues",
                            headers=headers,
                            **self._proxy_kwargs(),
                        ) as resp:
                            if resp.status != 200:
                                raise RuntimeError(f"GGG Leagues HTTP {resp.status}")
                            payload = await resp.json(content_type=None)
                        rows = payload.get("result") if isinstance(payload, dict) else None
                        if isinstance(rows, list):
                            poe2_leagues = [
                                str(r.get("id", "")).strip()
                                for r in rows
                                if isinstance(r, dict)
                                and str(r.get("realm", "")).lower() == "poe2"
                                and str(r.get("id", "")).strip()
                            ]
                            league_name = next(
                                (
                                    n
                                    for n in poe2_leagues
                                    if not n.startswith("HC ")
                                    and n not in {"Standard", "Hardcore"}
                                ),
                                poe2_leagues[0] if poe2_leagues else "",
                            )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        fb_err = str(exc).replace("\n", " ")[:200]
                        LOGGER.warning("GGG 官网赛季列表回退失败：%s", fb_err)
                        err_msg = f"{err_msg or ''}; 官网回退失败: {fb_err}".strip("; ")

            if league_name:
                self._league_cache_name = league_name
                self._league_cache_region = region
                self._league_cache_rates = rates
                self._league_cache_expires_at = now + LEAGUE_CACHE_SECONDS
                self._league_discovery_error = None
                return league_name, rates

            self._league_discovery_error = err_msg or "无法识别当前 PoE2 赛季"
            self._league_cache_expires_at = now + 60.0
            if self._league_cache_name and self._league_cache_region == region:
                return self._league_cache_name, self._league_cache_rates
            return "", rates

    async def _resolved_league_name(self) -> str:
        league, _ = await self._resolved_league_and_rates()
        return league

    # ------------------------------------------------------------------
    # Session & rate-limit helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _session_fingerprint(session_id: str) -> str:
        return hashlib.sha256(session_id.encode("utf-8")).hexdigest()

    @classmethod
    def _sanitize_session_id(cls, raw: str) -> str:
        """Extract POESESSID cleanly even from full multi-key ``Cookie: ...`` headers."""
        value = str(raw or "").strip()
        if not value:
            return ""
        if value.casefold().startswith("cookie:"):
            value = value.split(":", 1)[1].strip()
        for part in value.split(";"):
            seg = part.strip()
            if seg.casefold().startswith("poesessid="):
                value = seg.split("=", 1)[1].strip()
                break
        else:
            value = value.split(";", 1)[0].strip()
        if (
            not value
            or len(value) > 1024
            or any(ch.isspace() or ord(ch) < 32 for ch in value)
        ):
            return ""
        return value

    @classmethod
    def _session_is_paused(cls, state: dict[str, Any], session_id: str) -> bool:
        if not state.get("session_invalid"):
            return False
        if state.get("invalid_session_fingerprint") == cls._session_fingerprint(
            session_id
        ):
            return True
        state["session_invalid"] = False
        state["invalid_session_fingerprint"] = ""
        state["consecutive_403_count"] = 0
        if str(state.get("last_error", "")).startswith("Session ID"):
            state["last_error"] = None
        return False

    def _update_rate_limit_from_headers(
        self, headers: Any, status_code: int
    ) -> float:
        """Honor Retry-After and X-Rate-Limit-*-State penalty headers."""
        now = time.monotonic()
        delay = 0.0
        lower = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        retry_after = lower.get("retry-after")
        if retry_after:
            try:
                delay = max(delay, float(retry_after.strip()) + 2.0)
            except ValueError:
                pass
        for key in ("x-rate-limit-ip-state", "x-rate-limit-account-state"):
            raw = lower.get(key, "")
            for part in raw.split(","):
                segs = [s.strip() for s in part.split(":")]
                if len(segs) == 3:
                    try:
                        penalty = float(segs[2])
                        if penalty > 0:
                            delay = max(delay, penalty + 2.0)
                    except ValueError:
                        pass
        if status_code == 429 and delay <= 0:
            delay = 60.0
        if delay > 0:
            self._rate_limit_until = max(self._rate_limit_until, now + delay)
        return delay

    # ------------------------------------------------------------------
    # Background polling loop (with immediate wake + inter-account pacing)
    # ------------------------------------------------------------------

    async def _poll_loop(self) -> None:
        await self._ensure_state_loaded()
        not_ready_signature: tuple[bool, bool] | None = None
        while True:
            sleep_seconds = 30.0
            try:
                enabled = self._enabled()
                if not enabled:
                    ready = (False, False)
                    if ready != not_ready_signature:
                        not_ready_signature = ready
                        LOGGER.info("PoE2 交易监控暂未启用：请在插件设置中开启 monitor_enabled。")
                    sleep_seconds = 30.0
                else:
                    league, rates = await self._resolved_league_and_rates()
                    ready = (True, bool(league))
                    if not league:
                        if ready != not_ready_signature:
                            not_ready_signature = ready
                            LOGGER.info("PoE2 交易监控暂未执行：当前无法识别赛季，30 秒后重试。")
                        sleep_seconds = 30.0
                    else:
                        not_ready_signature = None
                        now = time.monotonic()
                        if self._rate_limit_until > now:
                            sleep_seconds = min(60.0, self._rate_limit_until - now)
                        else:
                            due_targets = await self._collect_due_targets(now)
                            interval = float(self._poll_interval_seconds())
                            for idx, (account_key, session_id) in enumerate(due_targets):
                                if idx > 0:
                                    await asyncio.sleep(INTER_ACCOUNT_POLL_DELAY)
                                if time.monotonic() < self._rate_limit_until:
                                    break
                                hit_429 = await self._poll_account(
                                    account_key, session_id, league, rates
                                )
                                slot_key = account_key if account_key is not None else "__legacy__"
                                self._next_poll_at[slot_key] = time.monotonic() + interval
                                if hit_429:
                                    # Stop current round immediately on HTTP 429 to protect IP!
                                    break

                            # Compute exact sleep until the earliest next account is due
                            now_after = time.monotonic()
                            if self._rate_limit_until > now_after:
                                sleep_seconds = min(120.0, self._rate_limit_until - now_after)
                            elif self._next_poll_at:
                                soonest = min(self._next_poll_at.values()) - now_after
                                sleep_seconds = max(5.0, min(interval, soonest))
                            else:
                                sleep_seconds = min(60.0, interval)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOGGER.warning("交易历史轮询流程异常：%s", str(exc)[:300])
                sleep_seconds = 30.0

            self._wake_event.clear()
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=sleep_seconds)
            except asyncio.TimeoutError:
                pass

    async def _collect_due_targets(self, now: float) -> list[tuple[str | None, str]]:
        due: list[tuple[str | None, str]] = []
        legacy_changed = False
        users_changed = False

        async with self._state_lock:
            legacy_session = self._session_id()
            if legacy_session and self._legacy_state["subscribers"]:
                was_invalid = bool(self._legacy_state.get("session_invalid"))
                is_paused = self._session_is_paused(self._legacy_state, legacy_session)
                if not is_paused and now >= self._next_poll_at.get("__legacy__", 0.0):
                    due.append((None, legacy_session))
                if was_invalid and not self._legacy_state.get("session_invalid"):
                    legacy_changed = True

            active_slot_keys = {"__legacy__"}
            for account_key, state in self._user_states.items():
                session_id = str(state.get("session_id", ""))
                if not session_id or not state.get("subscribers"):
                    continue
                active_slot_keys.add(account_key)
                was_invalid = bool(state.get("session_invalid"))
                is_paused = self._session_is_paused(state, session_id)
                if not is_paused and now >= self._next_poll_at.get(account_key, 0.0):
                    due.append((account_key, session_id))
                if was_invalid and not state.get("session_invalid"):
                    users_changed = True

            # Prune removed accounts from schedule map
            for stale in list(self._next_poll_at.keys()):
                if stale not in active_slot_keys:
                    self._next_poll_at.pop(stale, None)

            if legacy_changed:
                await self._save_legacy_state_locked()
            if users_changed:
                await self._save_user_states_locked()

        return due

    async def _poll_account(
        self,
        account_key: str | None,
        session_id: str,
        league: str,
        rates: ExchangeRates,
    ) -> bool:
        """Poll one account's trade history. Returns True if HTTP 429 was hit."""
        region = self._region()
        base = server_http_base(region)
        endpoint = f"{base}/api/trade2/history/{quote(league, safe='')}"
        lang = self._lang()
        accept_lang = (
            "zh-TW,zh;q=0.9,en;q=0.8" if lang == "zh-TW" else "zh-CN,zh;q=0.9,en;q=0.8"
        )
        headers = {
            "Accept": "application/json",
            "Accept-Language": accept_lang,
            "User-Agent": "AstrBotPoE2TradeAnnouncer/0.3.0",
            "Origin": base,
            "Referer": f"{base}/trade2",
            "Cookie": f"POESESSID={session_id}",
        }

        payload: Any = None
        for attempt in range(2):
            session = await self._ensure_http_session()
            try:
                async with session.get(
                    endpoint, headers=headers, **self._proxy_kwargs()
                ) as response:
                    backoff = self._update_rate_limit_from_headers(
                        response.headers, response.status
                    )
                    if response.status == 401:
                        await self._handle_auth_rejection(
                            account_key, session_id, 401, immediate=True
                        )
                        return False
                    if response.status == 403:
                        # Tolerate 1 transient Cloudflare WAF 403 before pausing
                        await self._handle_auth_rejection(
                            account_key, session_id, 403, immediate=False
                        )
                        return False
                    if response.status == 429:
                        await self._set_account_error(
                            account_key,
                            session_id,
                            f"交易 API 触发限流（HTTP 429），已自动冷却 {int(backoff or 60)} 秒。",
                        )
                        LOGGER.warning(
                            "交易 API 限流（429，冷却 %ds），账号：%s",
                            int(backoff or 60),
                            account_key or "legacy",
                        )
                        return True
                    if response.status >= 400:
                        if response.status == 400:
                            message = (
                                f"交易 API 赛季请求失败（HTTP 400），当前识别赛季为「{league}」。"
                            )
                        else:
                            message = f"交易 API 请求失败（HTTP {response.status}）。"
                        await self._set_account_error(account_key, session_id, message)
                        LOGGER.warning(
                            "交易 API 请求失败（HTTP %s），账号：%s",
                            response.status,
                            account_key or "legacy",
                        )
                        return False
                    body = await response.text()
                    try:
                        payload = json.loads(body)
                    except json.JSONDecodeError:
                        await self._set_account_error(
                            account_key, session_id, "交易 API 返回了无法解析的响应。"
                        )
                        return False
                break
            except asyncio.CancelledError:
                raise
            except RuntimeError as exc:
                if attempt == 0 and "session is closed" in str(exc).lower():
                    self._http_session = None
                    self._http_loop = None
                    continue
                await self._set_account_error(
                    account_key, session_id, "连接交易 API 失败，将于下次轮询重试。"
                )
                return False
            except Exception as exc:
                await self._set_account_error(
                    account_key, session_id, "连接交易 API 失败，将于下次轮询重试。"
                )
                LOGGER.warning(
                    "交易 API 轮询失败，账号：%s，错误：%s",
                    account_key or "legacy",
                    str(exc)[:300],
                )
                return False

        if not isinstance(payload, dict) or not isinstance(payload.get("result"), list):
            await self._set_account_error(
                account_key,
                session_id,
                f"交易赛季「{league}」未返回成交列表：{self._api_error_message(payload)}",
            )
            return False

        trades = [trade for trade in payload["result"] if isinstance(trade, dict)]
        await self._record_snapshot(account_key, session_id, league, trades, rates)
        return False

    async def _set_account_error(
        self, account_key: str | None, session_id: str, message: str
    ) -> None:
        async with self._state_lock:
            state = (
                self._legacy_state
                if account_key is None
                else self._user_states.get(account_key)
            )
            if not state:
                return
            if account_key is None:
                if self._session_id() != session_id:
                    return
            elif state.get("session_id") != session_id:
                return
            state["last_error"] = message
            if account_key is None:
                await self._save_legacy_state_locked()
            else:
                await self._save_user_states_locked()

    async def _handle_auth_rejection(
        self,
        account_key: str | None,
        session_id: str,
        status_code: int,
        *,
        immediate: bool,
    ) -> None:
        """Pause rejected sessions (immediate on 401; after 2 consecutive 403s)."""
        owner_umo = ""
        should_notify = False
        fingerprint = self._session_fingerprint(session_id)

        async with self._state_lock:
            state = (
                self._legacy_state
                if account_key is None
                else self._user_states.get(account_key)
            )
            if not state:
                return
            if account_key is None:
                if self._session_id() != session_id:
                    return
            elif state.get("session_id") != session_id:
                return

            if not immediate:
                cnt = int(state.get("consecutive_403_count", 0) or 0) + 1
                state["consecutive_403_count"] = cnt
                if cnt < 2:
                    state["last_error"] = (
                        "收到临时 HTTP 403（可能为 Cloudflare 波动），将在下一轮重试验证。"
                    )
                    if account_key is None:
                        await self._save_legacy_state_locked()
                    else:
                        await self._save_user_states_locked()
                    return

            should_notify = not (
                state.get("session_invalid")
                and state.get("invalid_session_fingerprint") == fingerprint
            )
            state["session_invalid"] = True
            state["invalid_session_fingerprint"] = fingerprint
            state["last_error"] = (
                f"Session ID 验证失败（HTTP {status_code}）；此账号轮询已暂停。"
            )
            owner_umo = str(state.get("private_umo", "") or "").strip()
            if account_key is None:
                await self._save_legacy_state_locked()
            else:
                await self._save_user_states_locked()

        if not should_notify or not owner_umo:
            return

        message = (
            f"⚠ Path of Exile 交易 API 拒绝了你的 POESESSID（HTTP {status_code}），"
            "该账号交易轮询已暂停。\n"
            "请私聊机器人重新发送：/poe2交易设置 <新的POESESSID>\n"
            "（原有群订阅与历史成交记录会自动保留，无需重新订阅。）"
        )
        try:
            await self.context.send_message(owner_umo, MessageChain([Plain(message)]))
        except Exception:
            LOGGER.exception("私聊通知 Session ID 失效失败；账号：%s", account_key)

    async def _record_snapshot(
        self,
        account_key: str | None,
        session_id: str,
        league: str,
        trades: list[dict[str, Any]],
        rates: ExchangeRates,
    ) -> list[dict[str, Any]]:
        """Persist snapshot atomically (single KV save) and push newly filtered trades."""
        await self._ensure_state_loaded()
        current: list[tuple[str, dict[str, Any]]] = []
        for trade in trades:
            trade_id = self._trade_id(trade)
            if trade_id:
                current.append((trade_id, trade))

        new_trades: list[tuple[str, dict[str, Any]]] = []
        recipients: list[str] = []
        lang = self._lang()
        default_admin_name = "管理員帳號" if lang == "zh-TW" else "管理员账号"
        owner_name = default_admin_name if account_key is None else "群友"
        user_min_amt = 0.0
        user_min_cur = "divine"
        scoped_league = f"{self._region()}:{league}"
        now_iso = datetime.now().astimezone().isoformat(timespec="seconds")

        async with self._state_lock:
            state = (
                self._legacy_state
                if account_key is None
                else self._user_states.get(account_key)
            )
            if not state:
                return []
            if account_key is None:
                if self._session_id() != session_id:
                    return []
            elif state.get("session_id") != session_id:
                return []

            state["consecutive_403_count"] = 0
            state["last_success_at"] = now_iso
            state["last_error"] = None

            previous_league = str(state.get("league_name", "") or "").strip()
            preserve_migrated_history = False
            if previous_league and previous_league not in {scoped_league, league}:
                state["seen_trade_ids"] = []
                state["trade_history"] = []
                state["baseline_ready"] = False
            elif not previous_league and state["baseline_ready"]:
                state["seen_trade_ids"] = []
                state["baseline_ready"] = False
                preserve_migrated_history = True
            state["league_name"] = scoped_league

            existing_ids = set(state["seen_trade_ids"])

            # Bug #4 fix: When a user refreshed an expired POESESSID, check if any trade ID
            # overlaps with existing seen_ids. If zero overlap and current has trades -> switched
            # to a different PoE account, so silently re-baseline without spamming old trades!
            if state.get("pending_session_verify"):
                state["pending_session_verify"] = False
                if existing_ids and current:
                    has_overlap = any(tid in existing_ids for tid, _ in current)
                    if not has_overlap:
                        state["seen_trade_ids"] = []
                        state["trade_history"] = []
                        state["baseline_ready"] = False
                        existing_ids = set()

            if not state["baseline_ready"]:
                state["seen_trade_ids"] = [trade_id for trade_id, _ in current][
                    :SEEN_TRADE_LIMIT
                ]
                current_history = [trade for _, trade in current]
                if preserve_migrated_history:
                    current_ids = {trade_id for trade_id, _ in current}
                    current_history.extend(
                        trade
                        for trade in state["trade_history"]
                        if self._trade_id(trade) not in current_ids
                    )
                state["trade_history"] = current_history[:TRADE_HISTORY_LIMIT]
                state["baseline_ready"] = True
                LOGGER.info(
                    "交易历史初始基线已记录 %d 笔（账号：%s），不会补发历史成交。",
                    len(current),
                    account_key or "legacy",
                )
            else:
                new_trades = [
                    (trade_id, trade)
                    for trade_id, trade in current
                    if trade_id not in existing_ids
                ]
                if new_trades:
                    current_ids = [trade_id for trade_id, _ in current]
                    state["seen_trade_ids"] = list(
                        dict.fromkeys(current_ids + state["seen_trade_ids"])
                    )[:SEEN_TRADE_LIMIT]
                    new_history = [trade for _, trade in new_trades]
                    new_history_ids = {
                        self._trade_id(trade) for trade in new_history
                    }
                    state["trade_history"] = (
                        new_history
                        + [
                            trade
                            for trade in state["trade_history"]
                            if self._trade_id(trade) not in new_history_ids
                        ]
                    )[:TRADE_HISTORY_LIMIT]
                    recipients = list(state["subscribers"])
                    # Bug #8 fix: Keep admin display label for legacy admin account!
                    if account_key is None:
                        owner_name = str(state.get("owner_name", "") or default_admin_name)
                    else:
                        owner_name = str(state.get("owner_name", "") or "群友")
                    user_min_amt = float(state.get("min_price_amount", 0.0) or 0.0)
                    user_min_cur = str(state.get("min_price_currency", "divine") or "divine")

            # Single atomic KV save (Bug #9 fix!)
            if account_key is None:
                await self._save_legacy_state_locked()
            else:
                await self._save_user_states_locked()

        if not new_trades:
            return []

        chronological = [trade for _, trade in reversed(new_trades)]
        # Apply global + per-user minimum price filter
        global_min_div = self._default_min_divine()
        filtered = [
            trade
            for trade in chronological
            if trade_meets_threshold(trade, user_min_amt, user_min_cur, rates)
            and trade_meets_threshold(trade, global_min_div, "divine", rates)
        ]

        if recipients and filtered:
            await self._send_trades_to_recipients(
                filtered,
                recipients,
                owner_name,
                account_key,
                league=league,
                rates=rates,
            )
        return filtered

    # ------------------------------------------------------------------
    # Rendering & sending notifications (PNG card + text fallback)
    # ------------------------------------------------------------------

    async def _download_icons(self, urls: list[str]) -> dict[str, bytes]:
        unique = list(
            dict.fromkeys(
                u.strip() for u in urls if isinstance(u, str) and u.startswith(("https://", "http://"))
            )
        )
        if not unique:
            return {}
        result: dict[str, bytes] = {}
        to_fetch: list[str] = []
        for u in unique:
            if u in self._icon_cache:
                result[u] = self._icon_cache[u]
            else:
                to_fetch.append(u)
        if not to_fetch:
            return result

        session = await self._ensure_http_session()
        timeout = aiohttp.ClientTimeout(total=10)
        headers = {"User-Agent": "AstrBotPoE2TradeAnnouncer/0.3.0"}

        async def _one(url: str) -> tuple[str, bytes | None]:
            try:
                async with session.get(
                    url, headers=headers, timeout=timeout, **self._proxy_kwargs()
                ) as resp:
                    if resp.status != 200:
                        return url, None
                    data = await resp.content.read(512_000)
                    return (url, data) if data else (url, None)
            except Exception:
                return url, None

        for url, data in await asyncio.gather(*(_one(u) for u in to_fetch)):
            if data:
                if len(self._icon_cache) >= 256:
                    self._icon_cache.pop(next(iter(self._icon_cache)))
                self._icon_cache[url] = data
                result[url] = data
        return result

    @staticmethod
    def _png_to_image_component(png_bytes: bytes) -> Any:
        from_bytes = getattr(Image, "fromBytes", None)
        if callable(from_bytes):
            return from_bytes(png_bytes)
        from_b64 = getattr(Image, "fromBase64", None)
        if callable(from_b64):
            return from_b64(base64.b64encode(png_bytes).decode("ascii"))
        raise RuntimeError("AstrBot Image supports neither fromBytes nor fromBase64")

    async def _render_trades_card(
        self,
        *,
        owner_name: str,
        trades: list[dict[str, Any]],
        league: str,
        rates: ExchangeRates,
        mode_badge: str = "成交通知",
        limit: int = TRADE_DETAIL_LIMIT,
    ) -> bytes | None:
        if not trades or not self._card_image_enabled():
            return None
        resolved_font = await ensure_cjk_font_available(
            custom_path=self._card_font_path(), proxy_url=self._proxy_url()
        )
        if not resolved_font:
            return None

        lang = self._lang()
        visible = trades[: max(1, limit)]
        hidden = max(0, len(trades) - len(visible))
        icon_urls = [
            str((t.get("item") or {}).get("icon", "") or "").strip()
            for t in visible
            if isinstance(t.get("item"), dict)
        ]
        icons = await self._download_icons(icon_urls)
        summary_line = self._format_revenue_summary(trades, rates, lang)
        srv_lbl = region_label(self._region(), lang)
        title = (
            f"{owner_name} 的 PoE2 成交通知"
            if lang == "zh-CN"
            else f"{owner_name} 的 PoE2 成交通知"
        )
        subtitle = (
            f"{srv_lbl} · 赛季：{league or '未知'} · 共 {len(trades)} 笔"
            if lang == "zh-CN"
            else f"{srv_lbl} · 賽季：{league or '未知'} · 共 {len(trades)} 筆"
        )
        try:
            return await asyncio.to_thread(
                render_trade_card_png,
                title=title,
                subtitle=subtitle,
                summary_line=summary_line,
                trades=visible,
                rates=rates,
                lang=lang,
                server_label=srv_lbl,
                mode_badge=mode_badge,
                icons_by_url=icons,
                hidden_count=hidden,
                font_path=resolved_font,
            )
        except Exception:
            LOGGER.exception("渲染成交卡片 PNG 失败，自动回退文字模式。")
            return None

    async def _send_trades_to_recipients(
        self,
        trades: list[dict[str, Any]],
        recipients: list[str],
        owner_name: str,
        account_key: str | None,
        *,
        league: str,
        rates: ExchangeRates,
    ) -> None:
        if not trades:
            return
        safe_owner_name = " ".join(str(owner_name or "群友").split())[:40]
        lang = self._lang()
        text = self._format_trade_batch(trades, safe_owner_name, rates, lang)
        sender_id = account_key.rsplit(":", 1)[-1] if account_key else ""

        card_png = await self._render_trades_card(
            owner_name=safe_owner_name,
            trades=trades,
            league=league,
            rates=rates,
            mode_badge="成交推送",
            limit=TRADE_DETAIL_LIMIT,
        )

        icons: list[str] = []
        if not card_png:
            for trade in trades[:TRADE_DETAIL_LIMIT]:
                item = trade.get("item") if isinstance(trade.get("item"), dict) else {}
                icon = str(item.get("icon", "") or "").strip()
                if icon.startswith(("https://", "http://")):
                    icons.append(icon)

        for umo in recipients:
            mention_components: list[Any] = []
            # Bug #9 fix: only attach QQ At() component on QQ-compatible platforms!
            if sender_id and self._is_group_umo(umo) and self._is_qq_umo(umo):
                mention_components.extend(
                    [At(qq=sender_id, name=safe_owner_name), Plain("\n")]
                )
            text_components = [*mention_components, Plain(text)]
            if card_png:
                try:
                    components = [
                        *mention_components,
                        self._png_to_image_component(card_png),
                    ]
                except Exception:
                    components = list(text_components)
            else:
                components = list(text_components)
                components.extend(Image.fromURL(icon) for icon in icons)

            try:
                sent = await self.context.send_message(umo, MessageChain(components))
                if not sent and len(components) > len(text_components):
                    sent = await self.context.send_message(
                        umo, MessageChain(text_components)
                    )
                if not sent:
                    LOGGER.warning("向已订阅会话发送成交提醒失败：%s", umo)
            except Exception:
                if len(components) > len(text_components):
                    try:
                        sent = await self.context.send_message(
                            umo, MessageChain(text_components)
                        )
                        if sent:
                            continue
                    except Exception:
                        pass
                LOGGER.exception("向已订阅会话发送成交提醒失败：%s", umo)

    # ------------------------------------------------------------------
    # Formatting & revenue statistics
    # ------------------------------------------------------------------

    @staticmethod
    def _trade_id(trade: dict[str, Any]) -> str:
        candidates = [
            trade.get("id"),
            trade.get("item_id"),
            (trade.get("item") or {}).get("id")
            if isinstance(trade.get("item"), dict)
            else None,
        ]
        for candidate in candidates:
            if candidate:
                return str(candidate)
        stable_data = json.dumps(trade, ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(stable_data.encode("utf-8")).hexdigest()

    @staticmethod
    def _api_error_message(payload: Any) -> str:
        error = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(error, dict):
            message = error.get("message") or error.get("name")
        elif isinstance(error, str):
            message = error
        else:
            message = None
        return str(message or "响应中没有交易列表").replace("\n", " ")[:300]

    @staticmethod
    def _aggregate_revenue(
        trades: list[dict[str, Any]], rates: ExchangeRates, lang: str
    ) -> tuple[list[tuple[str, Decimal]], float, int]:
        totals: dict[str, Decimal] = {}
        names: dict[str, str] = {}
        total_divine = 0.0
        priced = 0
        for trade in trades:
            price = trade.get("price") if isinstance(trade.get("price"), dict) else {}
            amount = price.get("amount")
            cur = str(price.get("currency", "") or "").strip()
            if amount is None or not cur:
                continue
            try:
                dec = Decimal(str(amount))
            except (InvalidOperation, ValueError):
                continue
            if not dec.is_finite():
                continue
            canon = canonical_currency(cur) or cur.casefold()
            totals[canon] = totals.get(canon, Decimal("0")) + dec
            names[canon] = currency_name(cur, lang)
            div_eq = rates.to_divine(dec, cur)
            if div_eq is not None:
                total_divine += div_eq
            priced += 1
        ordered = [(names[k], v) for k, v in totals.items()]
        return ordered, round(total_divine, 2), priced

    @classmethod
    def _format_revenue_summary(
        cls, trades: list[dict[str, Any]], rates: ExchangeRates, lang: str
    ) -> str:
        ordered, total_div, priced = cls._aggregate_revenue(trades, rates, lang)
        if not ordered:
            return "报价信息不完整，无法统计总额" if lang == "zh-CN" else "報價資訊不完整，無法統計總額"
        parts = [f"{format_decimal_amount(amt)} {cname}" for cname, amt in ordered]
        label = (
            "合计"
            if priced == len(trades)
            else ("可统计合计" if lang == "zh-CN" else "可統計合計")
        )
        d_lbl = "神圣石" if lang == "zh-CN" else "神聖石"
        est_suffix = (
            f"（折合 ≈ {format_decimal_amount(total_div)} {d_lbl}）"
            if total_div >= 0.01 and not (len(ordered) == 1 and ordered[0][0] == d_lbl)
            else ""
        )
        return f"{label}：{' + '.join(parts)}{est_suffix}"

    @staticmethod
    def _format_trade_detail(trade: dict[str, Any], lang: str = "zh-CN") -> str:
        item = trade.get("item") if isinstance(trade.get("item"), dict) else {}
        name = localize_item_name(item, lang)
        price = trade.get("price") if isinstance(trade.get("price"), dict) else {}
        amt = price.get("amount")
        cur = str(price.get("currency", "") or "").strip()
        price_text = (
            f"{format_decimal_amount(amt)} {currency_name(cur, lang)}"
            if amt is not None and cur
            else ("价格未提供" if lang == "zh-CN" else "價格未提供")
        )
        when = format_local_time(trade.get("time"))
        return f"- {name}｜{price_text}｜{when}"

    @classmethod
    def _format_trade_batch(
        cls,
        trades: list[dict[str, Any]],
        owner_name: str,
        rates: ExchangeRates,
        lang: str = "zh-CN",
    ) -> str:
        summary = cls._format_revenue_summary(trades, rates, lang)
        lines = [
            f"💰 {owner_name} 的 PoE2 成交通知",
            f"本轮新增 {len(trades)} 笔；{summary}"
            if lang == "zh-CN"
            else f"本輪新增 {len(trades)} 筆；{summary}",
        ]
        lines.extend(
            cls._format_trade_detail(trade, lang)
            for trade in trades[:TRADE_DETAIL_LIMIT]
        )
        hidden = len(trades) - TRADE_DETAIL_LIMIT
        if hidden > 0:
            lines.append(
                f"另有 {hidden} 笔成交未展开，发送 /poe2交易历史 查看更多。"
                if lang == "zh-CN"
                else f"另有 {hidden} 筆成交未展開，發送 /poe2交易历史 查看更多。"
            )
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Event / UMO helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _current_umo(event: AstrMessageEvent) -> str:
        return str(getattr(event, "unified_msg_origin", "") or "").strip()

    @staticmethod
    def _is_group_umo(umo: str) -> bool:
        parts = umo.split(":", 2)
        if len(parts) != 3:
            return False
        return parts[1].replace("_", "").casefold() == "groupmessage"

    @staticmethod
    def _is_qq_umo(umo: str) -> bool:
        platform = umo.split(":", 1)[0].casefold()
        return any(kw in platform for kw in QQ_PLATFORM_KEYWORDS)

    @staticmethod
    def _account_key(event: AstrMessageEvent) -> str:
        platform_id = str(event.get_platform_id() or "").strip()
        sender_id = str(event.get_sender_id() or "").strip()
        if not platform_id or not sender_id:
            return ""
        return f"{platform_id}:{sender_id}"

    @staticmethod
    def _event_command_argument(event: AstrMessageEvent) -> str:
        try:
            message = str(event.get_message_str() or "")
        except Exception:
            message = str(getattr(event, "message_str", "") or "")
        parts = message.strip().split(maxsplit=1)
        return parts[1].strip() if len(parts) > 1 else ""

    @classmethod
    def _parse_session_id(cls, event: AstrMessageEvent) -> str:
        return cls._sanitize_session_id(cls._event_command_argument(event))

    @staticmethod
    def _sender_name(event: AstrMessageEvent) -> str:
        try:
            name = str(event.get_sender_name() or "").strip()
        except Exception:
            name = ""
        return " ".join(name.split())[:40] or "群友"

    async def _remember_private_umo(
        self, event: AstrMessageEvent, account_key: str
    ) -> None:
        if not event.is_private_chat() or not account_key:
            return
        private_umo = self._current_umo(event)
        if not private_umo:
            return
        async with self._state_lock:
            state = self._user_states.get(account_key)
            if not state or not state.get("session_id"):
                return
            if state.get("private_umo") == private_umo:
                return
            previous_umo = state.get("private_umo", "")
            state["private_umo"] = private_umo
            if not await self._save_user_states_locked():
                state["private_umo"] = previous_umo

    # ------------------------------------------------------------------
    # QQ / Bot Commands
    # ------------------------------------------------------------------

    @filter.command("poe2交易帮助")
    async def help(self, event: AstrMessageEvent):
        """查看 PoE2 交易提醒的全部指令与安全绑定步骤。"""
        srv = region_label(self._region(), self._lang())
        host = server_http_base(self._region())
        yield event.plain_result(
            f"💰 PoE2 交易提醒（当前区服：{srv}）使用说明\n"
            "【1. 绑定个人 POESESSID（仅限私聊）】\n"
            f"1) 浏览器登录 {host}\n"
            "2) 按 F12 → Application/应用程序 → Cookies → 复制 POESESSID 的 Value\n"
            "3) 私聊机器人发送：/poe2交易设置 <POESESSID>\n\n"
            "【2. 群聊订阅与指令】\n"
            "• /poe2交易订阅 ：在群里或私聊开启你自己的成交通知（群里会自动 @ 你）\n"
            "• /poe2交易退订 ：取消当前会话的通知\n"
            "• /poe2交易门槛 <价格如 1d/50e/20c/0> ：过滤小单，只推高价值成交\n"
            "• /poe2交易检查 ：手动立刻检查一次你的最新成交（60 秒冷却）\n"
            "• /poe2交易统计 [今日|本周|全部] ：统计成交笔数、各通货总收入与折合神圣石\n"
            "• /poe2交易历史 ：查看你的最近成交（支持暗黑卡片图）\n"
            "• /poe2交易状态 ：查看监控状态、赛季汇率、门槛与最近检查时间\n"
            "• /poe2交易清除 ：【仅限私聊】删除本插件保存的凭据与个人记录\n\n"
            "🛡 安全提示：POESESSID 等同账号登录凭据，严禁发在群聊中！刷新过期会话会自动保留历史记录与群订阅。"
        )

    @filter.command("poe2交易设置")
    async def set_session(self, event: AstrMessageEvent):
        """仅在私聊中保存或刷新当前用户自己的 POESESSID。"""
        if not event.is_private_chat():
            yield event.plain_result(
                "⚠ 为保护账号安全，Session ID 仅限【私聊机器人】设置！\n"
                "若已误发到群聊，请立即撤回消息并在官网重新登录使旧会话失效。"
            )
            return

        account_key = self._account_key(event)
        session_id = self._parse_session_id(event)
        if not account_key:
            yield event.plain_result("无法识别你的平台账号，Session ID 未保存。")
            return
        if not session_id:
            yield event.plain_result(
                "格式：/poe2交易设置 <POESESSID>（也支持直接粘贴整段 Cookie: ... 或 POESESSID=...）。请仅在私聊中发送。"
            )
            return

        await self._ensure_state_loaded()
        preserved_history = False
        async with self._state_lock:
            previous = copy.deepcopy(self._user_states.get(account_key))
            state = copy.deepcopy(previous) if previous else self._new_account_state()
            if state.get("session_id") and state.get("session_id") != session_id:
                # Bug #4 fix: If refreshing an expired cookie, keep history & verify overlap on next poll!
                if state.get("session_invalid"):
                    state["pending_session_verify"] = True
                    preserved_history = True
                else:
                    state["seen_trade_ids"] = []
                    state["trade_history"] = []
                    state["baseline_ready"] = False
                    state["pending_session_verify"] = False
                    state["last_success_at"] = None
                    state["last_error"] = None
            state["session_id"] = session_id
            state["private_umo"] = self._current_umo(event)
            state["owner_name"] = self._sender_name(event)
            state["session_invalid"] = False
            state["invalid_session_fingerprint"] = ""
            state["consecutive_403_count"] = 0
            if str(state.get("last_error", "")).startswith(("Session ID", "收到临时 HTTP 403")):
                state["last_error"] = None
            self._user_states[account_key] = state
            saved = await self._save_user_states_locked()
            if not saved:
                if previous is None:
                    self._user_states.pop(account_key, None)
                else:
                    self._user_states[account_key] = previous

        if not saved:
            yield event.plain_result("保存失败，请稍后重试；Session ID 未确认保存。")
            return

        self._trigger_wake(account_key)
        note = "（已保留你的历史成交与原有群订阅，并立刻恢复轮询！）" if preserved_history else ""
        yield event.plain_result(
            f"✅ 你的 POESESSID 已安全绑定{note}\n"
            "请前往需要接收通知的群聊发送 /poe2交易订阅（或私聊发送 /poe2交易检查 立即拉取）。"
        )

    @filter.command("poe2交易清除")
    async def clear_session(self, event: AstrMessageEvent):
        """仅清除当前私聊用户在插件中的会话凭据和个人数据。"""
        if not event.is_private_chat():
            yield event.plain_result("请私聊机器人使用 /poe2交易清除。")
            return
        account_key = self._account_key(event)
        if not account_key:
            yield event.plain_result("无法识别你的平台账号。")
            return

        await self._ensure_state_loaded()
        async with self._state_lock:
            previous = copy.deepcopy(self._user_states.get(account_key))
            existed = previous is not None
            self._user_states.pop(account_key, None)
            saved = await self._save_user_states_locked()
            if not saved and previous is not None:
                self._user_states[account_key] = previous

        if not saved:
            yield event.plain_result("清除失败，请稍后重试；原有数据仍保留。")
        elif existed:
            self._next_poll_at.pop(account_key, None)
            yield event.plain_result(
                "✅ 已清除本插件保存的 POESESSID、个人历史记录和所有群订阅（不会使官网登录状态失效）。"
            )
        else:
            yield event.plain_result("当前没有保存你的个人交易数据。")

    @filter.command("poe2交易订阅")
    async def subscribe(self, event: AstrMessageEvent):
        """将当前会话加入当前用户自己的 PoE2 成交通知。"""
        await self._ensure_state_loaded()
        account_key = self._account_key(event)
        umo = self._current_umo(event)
        if not account_key or not umo:
            yield event.plain_result("无法识别当前对话，订阅未保存。")
            return
        await self._remember_private_umo(event, account_key)

        invalid_session = False
        async with self._state_lock:
            previous = copy.deepcopy(self._user_states.get(account_key))
            state = copy.deepcopy(previous) if previous else self._new_account_state()
            if not state.get("session_id"):
                saved = None
            elif self._session_is_paused(state, str(state["session_id"])):
                invalid_session = True
                saved = None
            else:
                state["owner_name"] = self._sender_name(event)
                state["subscribers"] = sorted(set(state["subscribers"]) | {umo})
                self._user_states[account_key] = state
                saved = await self._save_user_states_locked()
                if not saved:
                    if previous is None:
                        self._user_states.pop(account_key, None)
                    else:
                        self._user_states[account_key] = previous

        if invalid_session:
            yield event.plain_result(
                "⚠ 你的 POESESSID 已失效，请先私聊机器人重新发送 /poe2交易设置 <POESESSID>；原有群订阅会保留。"
            )
        elif saved is None:
            host = server_http_base(self._region())
            yield event.plain_result(
                f"🔑 订阅前请先私聊机器人绑定你的 POESESSID：\n"
                f"1. 浏览器登录 {host} → F12 → Application → Cookies 复制 POESESSID\n"
                "2. 私聊机器人发送：/poe2交易设置 <POESESSID>\n"
                "3. 绑定成功后回到本群再次发送 /poe2交易订阅"
            )
        elif not saved:
            yield event.plain_result("保存失败，请稍后重试；本次订阅未确认保存。")
        elif self._enabled():
            self._trigger_wake(account_key)
            yield event.plain_result(
                "✅ 已订阅此会话！有新成交时会立刻推送并 @ 你，后台已唤醒即将开始首次检查。"
            )
        else:
            yield event.plain_result(
                "✅ 已保存你的订阅；还需管理员在插件配置中开启 monitor_enabled。"
            )

    @filter.command("poe2交易退订")
    async def unsubscribe(self, event: AstrMessageEvent):
        """仅取消当前用户在当前会话中的 PoE2 成交提醒。"""
        await self._ensure_state_loaded()
        account_key = self._account_key(event)
        umo = self._current_umo(event)
        if not account_key or not umo:
            yield event.plain_result("无法识别当前对话。")
            return
        await self._remember_private_umo(event, account_key)
        async with self._state_lock:
            previous = copy.deepcopy(self._user_states.get(account_key))
            if previous is None:
                existed = False
                saved = True
            else:
                state = copy.deepcopy(previous)
                existed = umo in state["subscribers"]
                state["subscribers"] = [item for item in state["subscribers"] if item != umo]
                self._user_states[account_key] = state
                saved = await self._save_user_states_locked()
                if not saved:
                    self._user_states[account_key] = previous
        if not saved:
            yield event.plain_result("保存失败，请稍后重试。")
        else:
            yield event.plain_result(
                "✅ 已取消你在此会话的成交通知。" if existed else "你尚未订阅此会话的成交通知。"
            )

    @filter.command("poe2交易门槛")
    async def set_threshold(self, event: AstrMessageEvent):
        """设置当前用户自己的最低成交提醒价格门槛（如 1d / 50e / 20c / 0）。"""
        await self._ensure_state_loaded()
        account_key = self._account_key(event)
        if not account_key:
            yield event.plain_result("无法识别你的平台账号。")
            return
        await self._remember_private_umo(event, account_key)
        arg = self._event_command_argument(event)
        parsed = parse_price_threshold(arg)
        if parsed is None:
            yield event.plain_result(
                "格式：/poe2交易门槛 <价格>\n"
                "示例：/poe2交易门槛 1d（仅推 ≥1 神圣石）、/poe2交易门槛 50e（仅推 ≥50 崇高石）、/poe2交易门槛 0（推送全部）"
            )
            return

        async with self._state_lock:
            state = self._user_states.get(account_key)
            if not state or not state.get("session_id"):
                yield event.plain_result("请先私聊机器人发送 /poe2交易设置 <POESESSID> 完成绑定。")
                return
            state["min_price_amount"], state["min_price_currency"] = parsed
            saved = await self._save_user_states_locked()

        if not saved:
            yield event.plain_result("保存门槛失败，请稍后重试。")
            return
        yield event.plain_result(
            f"✅ 你的成交提醒最低门槛已设为：{format_threshold(parsed[0], parsed[1], self._lang())}"
        )

    @filter.command("poe2交易检查")
    async def check_now(self, event: AstrMessageEvent):
        """手动立刻检查一次当前用户自己的最新成交记录（带 60 秒冷却）。"""
        await self._ensure_state_loaded()
        account_key = self._account_key(event)
        if not account_key:
            yield event.plain_result("无法识别你的平台账号。")
            return
        await self._remember_private_umo(event, account_key)

        now = time.monotonic()
        last_check = self._manual_check_at.get(account_key, 0.0)
        if now - last_check < MANUAL_CHECK_COOLDOWN_SECONDS:
            remain = int(MANUAL_CHECK_COOLDOWN_SECONDS - (now - last_check)) + 1
            yield event.plain_result(f"⏳ 检查冷却中，请 {remain} 秒后再试（保护 API 不撞限流）。")
            return
        if now < self._rate_limit_until:
            remain = int(self._rate_limit_until - now) + 1
            yield event.plain_result(f"⏳ 当前处于官方 API 限流冷却中，请 {remain} 秒后再试。")
            return

        async with self._state_lock:
            state = copy.deepcopy(self._user_states.get(account_key))
        if not state or not state.get("session_id"):
            yield event.plain_result("请先私聊机器人发送 /poe2交易设置 <POESESSID> 绑定账号。")
            return
        if state.get("session_invalid"):
            yield event.plain_result("⚠ 你的 POESESSID 已失效，请先私聊 /poe2交易设置 <新的POESESSID> 更新。")
            return

        league, rates = await self._resolved_league_and_rates()
        if not league:
            yield event.plain_result(
                f"当前无法识别 PoE2 赛季：{self._league_discovery_error or '请稍后重试'}"
            )
            return

        self._manual_check_at[account_key] = now
        await self._poll_account(account_key, str(state["session_id"]), league, rates)
        self._next_poll_at[account_key] = time.monotonic() + float(
            self._poll_interval_seconds()
        )

        async with self._state_lock:
            updated = copy.deepcopy(self._user_states.get(account_key))
        if not updated:
            yield event.plain_result("账号数据已被清除。")
            return
        if updated.get("last_error"):
            yield event.plain_result(f"检查出现异常：{updated['last_error']}")
            return

        recent = updated.get("trade_history") or []
        if not recent:
            yield event.plain_result(f"✅ 已完成检查（赛季：{league}），目前暂无成交记录。")
            return

        owner_name = str(updated.get("owner_name") or self._sender_name(event))
        card_png = await self._render_trades_card(
            owner_name=owner_name,
            trades=recent[:5],
            league=league,
            rates=rates,
            mode_badge="手动检查",
            limit=5,
        )
        if card_png:
            yield event.chain_result([self._png_to_image_component(card_png)])
            return
        yield event.plain_result(
            f"✅ 已完成检查（赛季：{league}）\n"
            + self._format_recent_history(recent, rates, self._lang(), limit=5)
        )

    @filter.command("poe2交易统计")
    async def stats(self, event: AstrMessageEvent):
        """统计当前用户今日 / 本周 / 全部的成交笔数、各通货总收入及折合神圣石。"""
        await self._ensure_state_loaded()
        account_key = self._account_key(event)
        umo = self._current_umo(event)
        if not account_key:
            yield event.plain_result("无法识别你的平台账号。")
            return
        await self._remember_private_umo(event, account_key)

        async with self._state_lock:
            state = copy.deepcopy(self._user_states.get(account_key))
        if not event.is_private_chat() and (
            state is None or umo not in state["subscribers"]
        ):
            yield event.plain_result("请先在此群发送 /poe2交易订阅，再查看你的成交统计。")
            return

        trades = state.get("trade_history", []) if state else []
        if not trades:
            yield event.plain_result("目前暂无已记录的成交数据，请等待首次同步或发送 /poe2交易检查。")
            return

        arg = self._event_command_argument(event).strip().casefold()
        now_local = datetime.now().astimezone()
        if arg in {"week", "7d", "本周", "本週", "近7天", "一周"}:
            scope_label = "近 7 天"
            cutoff = now_local - timedelta(days=7)
            scoped = [
                t
                for t in trades
                if (dt := parse_trade_datetime(t.get("time"))) is not None
                and dt >= cutoff
            ]
        elif arg in {"all", "全部", "总计", "總計", "历史", "歷史"}:
            scope_label = f"全部缓存（最近 {len(trades)} 笔）"
            scoped = list(trades)
        else:
            scope_label = "今日"
            today_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
            scoped = [
                t
                for t in trades
                if (dt := parse_trade_datetime(t.get("time"))) is not None
                and dt >= today_start
            ]

        league, rates = await self._resolved_league_and_rates()
        lang = self._lang()
        if not scoped:
            yield event.plain_result(
                f"📊 {scope_label}暂无成交记录（可发送 /poe2交易统计 本周 或 /poe2交易统计 全部 查看）。"
            )
            return

        summary = self._format_revenue_summary(scoped, rates, lang)
        # Find highest single trade by Divine value
        best_trade: dict[str, Any] | None = None
        best_div = -1.0
        for t in scoped:
            price = t.get("price") if isinstance(t.get("price"), dict) else {}
            dv = rates.to_divine(price.get("amount"), str(price.get("currency", "") or ""))
            if dv is not None and dv > best_div:
                best_div = dv
                best_trade = t

        lines = [
            f"📊 {self._sender_name(event)} 的 PoE2 成交统计（{scope_label}）",
            f"区服与赛季：{region_label(self._region(), lang)} · {league or '未知'}",
            f"成交笔数：{len(scoped)} 笔",
            f"收益统计：{summary}",
        ]
        if best_trade is not None:
            lines.append(f"单笔最高：{self._format_trade_detail(best_trade, lang)[2:]}")
        if rates.divine_in_exalted > 0:
            lines.append(
                f"参考汇率：1 神圣石 ≈ {format_decimal_amount(round(rates.divine_in_exalted, 1))} 崇高石"
            )
        yield event.plain_result("\n".join(lines))

    @filter.command("poe2交易状态")
    async def status(self, event: AstrMessageEvent):
        """查看当前用户自己的交易提醒状态，不显示 Session ID。"""
        await self._ensure_state_loaded()
        account_key = self._account_key(event)
        if not account_key:
            yield event.plain_result("无法识别你的平台账号。")
            return
        await self._remember_private_umo(event, account_key)
        league, rates = await self._resolved_league_and_rates()
        async with self._state_lock:
            state = copy.deepcopy(
                self._user_states.get(account_key, self._new_account_state())
            )
        active = bool(
            self._enabled()
            and league
            and state.get("session_id")
            and state["subscribers"]
            and not state.get("session_invalid")
        )
        chat_subscribed = self._current_umo(event) in state["subscribers"]
        if state.get("session_invalid"):
            session_status = "🔴 已失效（轮询已暂停）"
        elif state.get("session_id"):
            session_status = "🟢 已绑定"
        else:
            session_status = "⚪ 未绑定"

        lang = self._lang()
        thresh_txt = format_threshold(
            float(state.get("min_price_amount", 0.0) or 0.0),
            str(state.get("min_price_currency", "divine") or "divine"),
            lang,
        )
        lines = [
            f"📊 PoE2 交易提醒状态（{region_label(self._region(), lang)}）",
            f"监控状态：{'🟢 运行中' if active else '⏸ 未启用 / 未完成设置'}",
            f"当前赛季：{league or '无法获取'}",
            f"个人 POESESSID：{session_status}",
            f"当前会话：{'已订阅' if chat_subscribed else '未订阅'}（共订阅 {len(state['subscribers'])} 个会话）",
            f"最低提醒门槛：{thresh_txt}",
            f"轮询间隔：{self._poll_interval_seconds() // 60} 分钟",
            f"卡片图片推送：{'已开启' if self._card_image_enabled() else '已关闭（纯文字）'}",
            f"最近成功检查：{state['last_success_at'] or '尚无'}",
        ]
        if rates.divine_in_exalted > 0:
            lines.append(
                f"参考汇率：1 神圣石 ≈ {format_decimal_amount(round(rates.divine_in_exalted, 1))} 崇高石"
            )
        if state["last_error"]:
            lines.append(f"最近错误：{state['last_error']}")
        if self._league_discovery_error:
            lines.append(f"赛季识别告警：{self._league_discovery_error}")
        yield event.plain_result("\n".join(lines))

    @classmethod
    def _format_recent_history(
        cls,
        trades: list[dict[str, Any]],
        rates: ExchangeRates,
        lang: str = "zh-CN",
        limit: int = 10,
    ) -> str:
        if not trades:
            return "目前暂无交易记录；首次成功检查会建立历史基线。"
        shown = trades[: max(1, limit)]
        summary = cls._format_revenue_summary(shown, rates, lang)
        lines = [f"📜 最近 PoE2 成交记录（展示 {len(shown)}/{len(trades)} 笔｜{summary}）："]
        for trade in shown:
            lines.append(cls._format_trade_detail(trade, lang))
        return "\n".join(lines)

    @filter.command("poe2交易历史")
    async def history(self, event: AstrMessageEvent):
        """查看当前用户自己的最近成交记录（支持暗黑卡片图）。"""
        await self._ensure_state_loaded()
        account_key = self._account_key(event)
        umo = self._current_umo(event)
        if not account_key:
            yield event.plain_result("无法识别你的平台账号。")
            return
        await self._remember_private_umo(event, account_key)
        async with self._state_lock:
            state = copy.deepcopy(self._user_states.get(account_key))
        if not event.is_private_chat() and (
            state is None or umo not in state["subscribers"]
        ):
            yield event.plain_result("请先在此群发送 /poe2交易订阅，再查看你的成交记录。")
            return

        trades = state.get("trade_history", []) if state else []
        league, rates = await self._resolved_league_and_rates()
        if trades:
            card_png = await self._render_trades_card(
                owner_name=str((state or {}).get("owner_name") or self._sender_name(event)),
                trades=trades[:8],
                league=league,
                rates=rates,
                mode_badge="历史成交",
                limit=8,
            )
            if card_png:
                yield event.chain_result([self._png_to_image_component(card_png)])
                return

        yield event.plain_result(
            self._format_recent_history(trades, rates, self._lang(), limit=10)
        )
