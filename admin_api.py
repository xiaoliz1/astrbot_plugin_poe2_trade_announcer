"""Native AstrBot 4.x Plugin View Web API service for PoE2 Trade Announcer."""

from __future__ import annotations

import copy
import logging
import time
from datetime import datetime, timedelta
from typing import Any

from .localization import (
    canonical_currency,
    currency_name,
    format_decimal_amount,
    format_local_time,
    format_threshold,
    localize_item_name,
    parse_price_threshold,
    parse_trade_datetime,
    rarity_badge,
    region_label,
    server_http_base,
)

LOGGER = logging.getLogger("astrbot_plugin_poe2_trade_announcer.admin_api")
PLUGIN_NAME = "astrbot_plugin_poe2_trade_announcer"


class AdminApiError(RuntimeError):
    """Structured HTTP error for Web API handlers."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


class TradeAdminService:
    """Backend data & action layer for the AstrBot sidebar dashboard."""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    def _account_rows_locked(
        self, rates: Any, lang: str
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        now_local = datetime.now().astimezone()
        today_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)

        def _build_row(
            account_key: str,
            state: dict[str, Any],
            session_id: str,
            is_legacy: bool,
        ) -> dict[str, Any]:
            fp = self.plugin._session_fingerprint(session_id)[:8] if session_id else ""
            history = state.get("trade_history") or []
            ordered, total_div, _ = self.plugin._aggregate_revenue(history, rates, lang)
            today_trades = [
                t
                for t in history
                if (dt := parse_trade_datetime(t.get("time"))) is not None
                and dt >= today_start
            ]
            _, today_div, _ = self.plugin._aggregate_revenue(today_trades, rates, lang)
            default_name = (
                ("管理員帳號" if lang == "zh-TW" else "管理员账号")
                if is_legacy
                else "群友"
            )
            min_amt = float(state.get("min_price_amount", 0.0) or 0.0)
            min_cur = str(state.get("min_price_currency", "divine") or "divine")
            return {
                "account_key": account_key,
                "is_legacy": is_legacy,
                "owner_name": str(state.get("owner_name") or default_name),
                "has_session": bool(session_id),
                "session_invalid": bool(state.get("session_invalid")),
                "fp_short": fp,
                "subscriber_count": len(state.get("subscribers") or []),
                "subscribers": list(state.get("subscribers") or []),
                "trade_count": len(history),
                "today_count": len(today_trades),
                "total_divine": round(total_div, 2),
                "today_divine": round(today_div, 2),
                "revenue_parts": [
                    f"{format_decimal_amount(a)} {n}" for n, a in ordered
                ],
                "min_price_amount": min_amt,
                "min_price_currency": min_cur,
                "threshold_text": format_threshold(min_amt, min_cur, lang),
                "last_success_at": state.get("last_success_at"),
                "last_error": state.get("last_error"),
                "can_remind": bool(str(state.get("private_umo", "") or "").strip()),
                "can_delete": not is_legacy,
            }

        legacy_sid = self.plugin._session_id()
        if legacy_sid or self.plugin._legacy_state.get("subscribers") or self.plugin._legacy_state.get("trade_history"):
            rows.append(
                _build_row("__legacy__", self.plugin._legacy_state, legacy_sid, True)
            )

        for account_key, state in sorted(
            self.plugin._user_states.items(),
            key=lambda kv: (
                bool(kv[1].get("session_invalid")),
                -len(kv[1].get("trade_history") or []),
                str(kv[1].get("owner_name", "")).casefold(),
            ),
        ):
            rows.append(
                _build_row(
                    account_key,
                    state,
                    str(state.get("session_id", "") or ""),
                    False,
                )
            )
        return rows

    async def get_overview(self) -> dict[str, Any]:
        await self.plugin._ensure_state_loaded()
        league, rates = await self.plugin._resolved_league_and_rates()
        region = self.plugin._region()
        lang = self.plugin._lang()

        async with self.plugin._state_lock:
            accounts = self._account_rows_locked(rates, lang)

        total_accounts = len(accounts)
        valid_accounts = sum(
            1 for a in accounts if a["has_session"] and not a["session_invalid"]
        )
        invalid_accounts = sum(1 for a in accounts if a["session_invalid"])
        total_trades = sum(a["trade_count"] for a in accounts)
        today_trades = sum(a["today_count"] for a in accounts)
        total_divine = round(sum(a["total_divine"] for a in accounts), 2)
        today_divine = round(sum(a["today_divine"] for a in accounts), 2)

        enabled = self.plugin._enabled()
        warnings: list[str] = []
        if not enabled:
            warnings.append("监控总开关 monitor_enabled 未开启（请在 AstrBot 插件设置中开启）")
        if not league:
            warnings.append(
                f"当前未能识别 PoE2 赛季：{self.plugin._league_discovery_error or '请稍后重试或配置 league_override'}"
            )
        if total_accounts == 0:
            warnings.append("尚无用户绑定 POESESSID（请私聊机器人发送 /poe2交易设置 <POESESSID>）")
        if invalid_accounts > 0:
            warnings.append(f"有 {invalid_accounts} 个账号的 POESESSID 已失效，请在「绑定账号」页催促更新")

        rl_remain = max(0, int(self.plugin._rate_limit_until - time.monotonic()))
        return {
            "monitor_enabled": enabled,
            "region": region,
            "region_label": region_label(region, lang),
            "server_base": server_http_base(region),
            "language": lang,
            "league": league,
            "league_error": self.plugin._league_discovery_error,
            "rates": {
                "divine_in_exalted": round(rates.divine_in_exalted, 2),
                "divine_in_chaos": round(rates.divine_in_chaos, 2),
            },
            "poll_interval_minutes": self.plugin._poll_interval_seconds() // 60,
            "card_image_enabled": self.plugin._card_image_enabled(),
            "default_min_price_divine": self.plugin._default_min_divine(),
            "rate_limit_remaining_seconds": rl_remain,
            "total_accounts": total_accounts,
            "valid_accounts": valid_accounts,
            "invalid_accounts": invalid_accounts,
            "total_trades": total_trades,
            "today_trades": today_trades,
            "total_divine": total_divine,
            "today_divine": today_divine,
            "warnings": warnings,
        }

    async def refresh_league(self) -> dict[str, Any]:
        league, rates = await self.plugin._resolved_league_and_rates(force_refresh=True)
        if not league:
            raise AdminApiError(
                self.plugin._league_discovery_error or "刷新赛季失败", status_code=502
            )
        return {
            "league": league,
            "rates": {
                "divine_in_exalted": round(rates.divine_in_exalted, 2),
                "divine_in_chaos": round(rates.divine_in_chaos, 2),
            },
        }

    async def list_accounts(self) -> list[dict[str, Any]]:
        await self.plugin._ensure_state_loaded()
        _, rates = await self.plugin._resolved_league_and_rates()
        lang = self.plugin._lang()
        async with self.plugin._state_lock:
            return self._account_rows_locked(rates, lang)

    async def get_trades(
        self,
        *,
        account: str = "",
        scope: str = "all",
        currency: str = "",
        sort: str = "time_desc",
        q: str = "",
        min_divine: float = 0.0,
        limit: int = 80,
    ) -> dict[str, Any]:
        await self.plugin._ensure_state_loaded()
        _, rates = await self.plugin._resolved_league_and_rates()
        lang = self.plugin._lang()

        acct_filter = str(account or "").strip()
        scope_mode = str(scope or "all").strip().lower()
        cur_filter = canonical_currency(currency) if str(currency or "").strip() else ""
        sort_mode = str(sort or "time_desc").strip().lower()
        if sort_mode not in {"time_desc", "time_asc", "price_desc", "price_asc"}:
            sort_mode = "time_desc"
        search_q = str(q or "").strip().casefold()
        try:
            min_div_val = max(0.0, float(min_divine or 0.0))
        except (TypeError, ValueError):
            min_div_val = 0.0
        safe_limit = max(1, min(300, int(limit or 80)))

        now_local = datetime.now().astimezone()
        cutoff: datetime | None = None
        if scope_mode == "today":
            cutoff = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        elif scope_mode == "week":
            cutoff = now_local - timedelta(days=7)

        sources: list[tuple[str, str, list[dict[str, Any]]]] = []
        async with self.plugin._state_lock:
            if self.plugin._legacy_state.get("trade_history"):
                sources.append(
                    (
                        "__legacy__",
                        str(
                            self.plugin._legacy_state.get("owner_name")
                            or ("管理員帳號" if lang == "zh-TW" else "管理员账号")
                        ),
                        copy.deepcopy(self.plugin._legacy_state.get("trade_history") or []),
                    )
                )
            for ak, st in self.plugin._user_states.items():
                if st.get("trade_history"):
                    sources.append(
                        (
                            ak,
                            str(st.get("owner_name") or "群友"),
                            copy.deepcopy(st.get("trade_history") or []),
                        )
                    )

        items: list[dict[str, Any]] = []
        for ak, owner_name, history in sources:
            if acct_filter and ak != acct_filter:
                continue
            for trade in history:
                if cutoff is not None:
                    dt = parse_trade_datetime(trade.get("time"))
                    if dt is None or dt < cutoff:
                        continue
                item = trade.get("item") if isinstance(trade.get("item"), dict) else {}
                price = trade.get("price") if isinstance(trade.get("price"), dict) else {}
                raw_amt = price.get("amount")
                raw_cur = str(price.get("currency", "") or "").strip()
                canon_cur = canonical_currency(raw_cur) if raw_cur else ""
                if cur_filter and canon_cur != cur_filter:
                    continue

                div_val = rates.to_divine(raw_amt, raw_cur) if raw_amt is not None and raw_cur else None
                if div_val is None and canon_cur == "mirror" and raw_amt is not None:
                    try:
                        div_val = float(raw_amt) * 1_000_000.0
                    except (TypeError, ValueError):
                        div_val = None
                if min_div_val > 0 and (div_val is None or div_val < min_div_val):
                    continue

                item_name = localize_item_name(item, lang)
                if search_q:
                    hay = f"{item_name} {owner_name} {item.get('name', '')} {item.get('baseType', '')}".casefold()
                    if search_q not in hay:
                        continue

                _, rarity_lbl = rarity_badge(item, lang)
                price_text = (
                    f"{format_decimal_amount(raw_amt)} {currency_name(raw_cur, lang)}"
                    if raw_amt is not None and raw_cur
                    else "价格未提供"
                )
                icon_url = str(item.get("icon", "") or "").strip()
                if not icon_url.startswith(("https://", "http://")):
                    icon_url = ""

                items.append(
                    {
                        "id": self.plugin._trade_id(trade),
                        "account_key": ak,
                        "owner_name": owner_name,
                        "item_name": item_name,
                        "rarity_zh": rarity_lbl,
                        "ilvl": item.get("ilvl") if isinstance(item.get("ilvl"), int) else None,
                        "corrupted": bool(item.get("corrupted", False)),
                        "icon": icon_url,
                        "price_amount": raw_amt,
                        "price_currency": canon_cur or raw_cur,
                        "price_text": price_text,
                        "divine_value": round(div_val, 4) if div_val is not None else None,
                        "time_iso": str(trade.get("time") or ""),
                        "time_local": format_local_time(trade.get("time")),
                    }
                )

        if sort_mode == "time_asc":
            items.sort(key=lambda x: (x["time_iso"] == "", x["time_iso"]))
        elif sort_mode == "price_desc":
            items.sort(key=lambda x: x["time_iso"], reverse=True)
            items.sort(
                key=lambda x: (
                    x["divine_value"] is not None,
                    float(x["divine_value"] or 0.0),
                ),
                reverse=True,
            )
        elif sort_mode == "price_asc":
            items.sort(key=lambda x: x["time_iso"], reverse=True)
            items.sort(
                key=lambda x: (
                    x["divine_value"] is None,
                    float(x["divine_value"] or 0.0),
                )
            )
        else:
            items.sort(key=lambda x: x["time_iso"], reverse=True)

        total_div = round(
            sum(float(x["divine_value"]) for x in items if isinstance(x["divine_value"], (int, float))),
            2,
        )
        return {
            "items": items[:safe_limit],
            "total": len(items),
            "total_divine": total_div,
            "sort": sort_mode,
        }

    async def check_account(self, account_key: str) -> dict[str, Any]:
        await self.plugin._ensure_state_loaded()
        key = str(account_key or "").strip()
        if not key:
            raise AdminApiError("缺少账号标识", status_code=400)

        is_legacy = key == "__legacy__"
        async with self.plugin._state_lock:
            state = (
                self.plugin._legacy_state
                if is_legacy
                else self.plugin._user_states.get(key)
            )
            if not state:
                raise AdminApiError("账号不存在", status_code=404)
            sid = (
                self.plugin._session_id()
                if is_legacy
                else str(state.get("session_id", "") or "")
            )
        if not sid:
            raise AdminApiError("该账号尚未绑定 POESESSID", status_code=400)

        league, rates = await self.plugin._resolved_league_and_rates()
        if not league:
            raise AdminApiError("当前无法识别赛季", status_code=502)

        await self.plugin._poll_account(None if is_legacy else key, sid, league, rates)
        self.plugin._next_poll_at[key] = time.monotonic() + float(
            self.plugin._poll_interval_seconds()
        )
        async with self.plugin._state_lock:
            updated = (
                self.plugin._legacy_state
                if is_legacy
                else self.plugin._user_states.get(key)
            )
            err = updated.get("last_error") if updated else None
            count = len(updated.get("trade_history") or []) if updated else 0
        if err:
            raise AdminApiError(str(err), status_code=502)
        return {"checked": key, "trade_count": count}

    async def set_account_threshold(self, body: dict[str, Any]) -> dict[str, Any]:
        await self.plugin._ensure_state_loaded()
        key = str(body.get("account_key", "") or "").strip()
        if not key:
            raise AdminApiError("缺少账号标识", status_code=400)
        parsed = parse_price_threshold(str(body.get("threshold", "0") or "0"))
        if parsed is None:
            raise AdminApiError("门槛格式无效（支持如 1d、50e、20c、0）", status_code=400)

        is_legacy = key == "__legacy__"
        async with self.plugin._state_lock:
            state = (
                self.plugin._legacy_state
                if is_legacy
                else self.plugin._user_states.get(key)
            )
            if not state:
                raise AdminApiError("账号不存在", status_code=404)
            state["min_price_amount"], state["min_price_currency"] = parsed
            ok = (
                await self.plugin._save_legacy_state_locked()
                if is_legacy
                else await self.plugin._save_user_states_locked()
            )
        if not ok:
            raise AdminApiError("保存失败", status_code=500)
        return {
            "account_key": key,
            "threshold_text": format_threshold(parsed[0], parsed[1], self.plugin._lang()),
        }

    async def remind_account(self, account_key: str) -> dict[str, Any]:
        await self.plugin._ensure_state_loaded()
        key = str(account_key or "").strip()
        if not key or key == "__legacy__":
            raise AdminApiError("该账号不支持私聊提醒", status_code=400)
        async with self.plugin._state_lock:
            state = self.plugin._user_states.get(key)
            if not state:
                raise AdminApiError("账号不存在", status_code=404)
            private_umo = str(state.get("private_umo", "") or "").strip()
            owner_name = str(state.get("owner_name", "") or "群友").strip()
            is_invalid = bool(state.get("session_invalid"))
        if not private_umo:
            raise AdminApiError("该用户缺少私聊会话记录，无法主动私聊提醒", status_code=400)

        host = server_http_base(self.plugin._region())
        intro = (
            f"⚠ {owner_name} 你好，你的 PoE2 交易提醒 POESESSID 已失效，轮询已暂停。"
            if is_invalid
            else f"🔔 {owner_name} 你好，管理员提醒你检查并更新 PoE2 交易提醒的 POESESSID。"
        )
        msg = (
            f"{intro}\n"
            f"请登录 {host} → 按 F12 → Application → Cookies 复制 POESESSID，\n"
            "然后直接在本私聊回复：/poe2交易设置 <POESESSID>（历史与群订阅会自动保留）。"
        )
        from astrbot.api.event import MessageChain
        from astrbot.api.message_components import Plain

        try:
            sent = await self.plugin.context.send_message(
                private_umo, MessageChain([Plain(msg)])
            )
        except Exception as exc:
            raise AdminApiError(f"发送私聊提醒失败：{str(exc)[:120]}", status_code=502) from exc
        if not sent:
            raise AdminApiError("私聊发送失败（可能未加好友或拦截私聊）", status_code=502)
        return {"reminded": key, "owner_name": owner_name}

    async def delete_account(self, account_key: str) -> dict[str, Any]:
        await self.plugin._ensure_state_loaded()
        key = str(account_key or "").strip()
        if not key or key == "__legacy__":
            raise AdminApiError("旧版管理员配置请在插件设置中清空 poe2_session_id", status_code=400)
        async with self.plugin._state_lock:
            removed = self.plugin._user_states.pop(key, None)
            if removed is None:
                raise AdminApiError("账号不存在", status_code=404)
            ok = await self.plugin._save_user_states_locked()
        if not ok:
            raise AdminApiError("保存失败", status_code=500)
        self.plugin._next_poll_at.pop(key, None)
        return {"deleted": key}


def register_astrbot_web_apis(context: Any, service: TradeAdminService) -> int:
    """Register native AstrBot 4.x Plugin View routes via ``context.register_web_api``."""
    register_fn = getattr(context, "register_web_api", None)
    if not callable(register_fn):
        return 0

    try:
        from astrbot.api.web import error_response, json_response, request as web_request
    except ImportError:
        return 0

    def _ok(data: Any) -> Any:
        return json_response({"status": "ok", "data": data})

    def _err(exc: Exception) -> Any:
        if isinstance(exc, AdminApiError):
            return error_response(str(exc), status_code=exc.status_code)
        LOGGER.exception("AstrBot 交易提醒后台 API 异常")
        return error_response(f"服务器内部错误：{str(exc)[:200]}", status_code=500)

    async def _read_body() -> dict[str, Any]:
        data = await web_request.json({})
        return data if isinstance(data, dict) else {}

    async def api_overview():
        try:
            return _ok(await service.get_overview())
        except Exception as exc:
            return _err(exc)

    async def api_refresh_league():
        try:
            return _ok(await service.refresh_league())
        except Exception as exc:
            return _err(exc)

    async def api_accounts():
        try:
            return _ok(await service.list_accounts())
        except Exception as exc:
            return _err(exc)

    async def api_accounts_check():
        try:
            body = await _read_body()
            return _ok(await service.check_account(str(body.get("account_key", ""))))
        except Exception as exc:
            return _err(exc)

    async def api_accounts_threshold():
        try:
            return _ok(await service.set_account_threshold(await _read_body()))
        except Exception as exc:
            return _err(exc)

    async def api_accounts_remind():
        try:
            body = await _read_body()
            return _ok(await service.remind_account(str(body.get("account_key", ""))))
        except Exception as exc:
            return _err(exc)

    async def api_accounts_delete():
        try:
            body = await _read_body()
            return _ok(await service.delete_account(str(body.get("account_key", ""))))
        except Exception as exc:
            return _err(exc)

    async def api_trades():
        try:
            q = web_request.query
            try:
                limit = int(q.get("limit", "80") or 80)
            except ValueError:
                limit = 80
            try:
                min_divine = float(q.get("min_divine", "0") or 0)
            except ValueError:
                min_divine = 0.0
            return _ok(
                await service.get_trades(
                    account=str(q.get("account", "") or ""),
                    scope=str(q.get("scope", "all") or "all"),
                    currency=str(q.get("currency", "") or ""),
                    sort=str(q.get("sort", "time_desc") or "time_desc"),
                    q=str(q.get("q", "") or ""),
                    min_divine=min_divine,
                    limit=limit,
                )
            )
        except Exception as exc:
            return _err(exc)

    routes: list[tuple[str, Any, list[str], str]] = [
        (f"/{PLUGIN_NAME}/overview", api_overview, ["GET"], "PoE2 交易提醒后台概览"),
        (f"/{PLUGIN_NAME}/refresh-league", api_refresh_league, ["POST"], "刷新当前赛季与汇率"),
        (f"/{PLUGIN_NAME}/accounts", api_accounts, ["GET"], "获取脱敏绑定账号与收益统计"),
        (f"/{PLUGIN_NAME}/accounts/check", api_accounts_check, ["POST"], "手动检查指定账号成交"),
        (f"/{PLUGIN_NAME}/accounts/threshold", api_accounts_threshold, ["POST"], "修改账号最低提醒门槛"),
        (f"/{PLUGIN_NAME}/accounts/remind", api_accounts_remind, ["POST"], "私聊提醒更新 POESESSID"),
        (f"/{PLUGIN_NAME}/accounts/delete", api_accounts_delete, ["POST"], "清除指定用户数据"),
        (f"/{PLUGIN_NAME}/trades", api_trades, ["GET"], "获取多用户成交记录流"),
    ]
    for route, handler, methods, desc in routes:
        register_fn(route, handler, methods, desc)
    LOGGER.info("已向 AstrBot 侧边栏注册 %d 个交易提醒后台 API 路由。", len(routes))
    return len(routes)
