#!/usr/bin/env python3
"""recommendation 自动触发执行器 (长跑进程)。

启动顺序:
  1. 拿 PG advisory lock,确保整个集群只有一个 executor 在跑
  2. 启动 BinanceBTCPriceWatcher,把价格事件 enqueue 进 TriggerEngine
  3. TriggerEngine.start() — worker thread 从 queue 消费 + refresh thread 每 30s 刷 DB
  4. SIGTERM/SIGINT 优雅退出

非目标(v1):
  - 不订阅 Polymarket 价格(poly_bid/poly_ask 类 trigger 暂不支持)
  - 不处理 cancel(状态机不同)
  - 不做跨实例限速(只靠 advisory lock 强制单实例)
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import select
import signal
import socket
import sys
import time
from pathlib import Path
from typing import Any, Optional

# 项目根加入 sys.path,与其他 root entry 对齐
_PROJECT_ROOT = Path(__file__).resolve().parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from py_clob_client_v2.clob_types import OrderType  # noqa: E402

from data.polymarket import (
    buy_order,
    sell_order,
    get_best_prices,
    get_balance_allowance,
    get_positions,
    get_order_detail,
    get_last_order_error,
    get_market_metadata,
)  # noqa: E402
from services.shared.watchers import BinanceBTCPriceWatcher  # noqa: E402
from services.recommendation_db import RecommendationDB  # noqa: E402
from services.recommendation_trigger import auto_trigger_db as atdb  # noqa: E402
from services.recommendation_trigger.engine import TriggerEngine, _PlanEntry  # noqa: E402
from services import execution_quality as _eq  # noqa: E402
from services import manual_pending_orders as _mpo  # noqa: E402

logger = logging.getLogger("recommendation_auto_executor")

# 与 dashboard manual 路径(app.APP_PM_PROFILE)以及 position_analyze 的 ANALYZE_PROFILE
# 使用同一份 profile,避免 AI 看 A 账号持仓/净值,executor 却下单到 B 账号导致 size 错配。
# 优先级: AUTO_EXECUTOR_PM_PROFILE → POLYMARKET_PROFILE → "analyze"
# 注意:.env 中 POLYMARKET_PROFILE=trade 是给 5m_trade 用的,这里必须显式覆盖。
AUTO_EXECUTOR_PM_PROFILE = (
    os.getenv("AUTO_EXECUTOR_PM_PROFILE")
    or os.getenv("POLYMARKET_PROFILE")
    or "analyze"
)
RATE_LIMIT_PER_MINUTE = int(os.getenv("AUTO_EXECUTE_RATE_PER_MINUTE", "6"))
DRY_RUN = os.getenv("AUTO_EXECUTE_DRY_RUN", "0").strip() in {"1", "true", "TRUE", "yes"}
KILLSWITCH = os.getenv("AUTO_EXECUTE_KILLSWITCH", "0").strip() in {"1", "true", "TRUE", "yes"}


_db = RecommendationDB()


class _BTCOneMinuteCloseBuilder:
    """用 aggTrade tick 聚合出已收盘的 1m BTC K 线 close。"""

    def __init__(self) -> None:
        self._minute_start_ms: Optional[int] = None
        self._open: Optional[float] = None
        self._high: Optional[float] = None
        self._low: Optional[float] = None
        self._close: Optional[float] = None

    def update(self, *, price: float, event_ms: int) -> Optional[dict[str, Any]]:
        minute_start_ms = int(event_ms // 60_000 * 60_000)
        if self._minute_start_ms is None:
            self._start_new(minute_start_ms, price)
            return None

        if minute_start_ms == self._minute_start_ms:
            self._high = max(float(self._high or price), price)
            self._low = min(float(self._low or price), price)
            self._close = price
            return None

        closed = {
            "open_time_ms": self._minute_start_ms,
            "close_time_ms": self._minute_start_ms + 60_000,
            "open": float(self._open or price),
            "high": float(self._high or price),
            "low": float(self._low or price),
            "close": float(self._close or price),
        }
        self._start_new(minute_start_ms, price)
        return closed

    def _start_new(self, minute_start_ms: int, price: float) -> None:
        self._minute_start_ms = minute_start_ms
        self._open = price
        self._high = price
        self._low = price
        self._close = price


def _executor_label() -> str:
    try:
        host = socket.gethostname() or "executor"
    except Exception:  # noqa: BLE001
        host = "executor"
    safe = "".join(c for c in host if c.isalnum() or c in {"-", "_", "."})[:48]
    return f"auto_executor@{safe}"


def _execute(entry: _PlanEntry, ctx: dict[str, Any]) -> None:
    """engine 调到这里:对该 plan 执行原子 claim + 真实下单 + record_action + mark_plan_*。

    关键约束:
      - DRY_RUN 模式下**不**消费 plan(不调 claim,只 log)
      - 否则必须先 atdb.claim_auto_plan_for_execution(),失败直接放弃
      - frozen_payload 是 enable 时锁定的执行参数,fire 时不再 re-derive
      - record_action 带 triggered_by='auto' + plan_id
      - 成功:mark_plan_fired;失败:mark_plan_failed
    """
    plan_id = entry.plan_id
    item_id = entry.item_id
    action = entry.action_type
    payload = entry.frozen_payload

    market_id = str(payload.get("market_id") or "").strip()
    token_id = str(payload.get("token_id") or "").strip()
    try:
        # 兼容历史字段名:limit_price/size_shares 与 price/size 都接受
        price = float(payload.get("limit_price") or payload.get("price") or 0.0)
        size = float(payload.get("size_shares") or payload.get("size") or 0.0)
    except (TypeError, ValueError):
        price = 0.0
        size = 0.0

    if not market_id or not token_id or price <= 0 or size <= 0:
        logger.error(
            "[plan %s item %s] frozen_payload 字段非法,放弃: market_id=%s token_id=%s price=%s size=%s",
            plan_id, item_id, market_id, token_id, price, size,
        )
        return

    if DRY_RUN:
        logger.info("[plan %s item %s] DRY-RUN: 命中触发条件但不执行真实下单 ctx=%s", plan_id, item_id, ctx)
        # 仅日志, 不写 actions / 不改 plan / 不改 item, 避免污染真实状态(参考 rubber-duck #7)
        return

    try:
        claim = atdb.claim_auto_plan_for_execution(plan_id=plan_id)
    except atdb.AutoTriggerClaimError as exc:
        logger.warning("[plan %s] claim 拒: %s", plan_id, exc)
        return

    logger.info(
        "[plan %s item %s] AUTO FIRE action=%s market=%s price=%s size=%s ctx=%s claim=%s",
        plan_id, item_id, action, market_id, price, size, ctx, claim,
    )

    request_payload = {
        "market_id": market_id,
        "token_id": token_id,
        "price": price,
        "size": size,
        "frozen": payload,
        "trigger_ctx": ctx,
        "plan_id": plan_id,
    }

    raw_order_type = str(payload.get("order_type") or "GTC").strip().upper()
    sell_order_type = OrderType.GTC if raw_order_type == "GTC" else OrderType.FAK

    try:
        if action == "buy":
            order_id = buy_order(
                market_id=market_id,
                token_id=token_id,
                price=price,
                size=size,
                profile=AUTO_EXECUTOR_PM_PROFILE,
            )
        elif action == "sell":
            order_id = sell_order(
                market_id=market_id,
                token_id=token_id,
                price=price,
                size=size,
                profile=AUTO_EXECUTOR_PM_PROFILE,
                order_type=sell_order_type,
            )
        else:
            order_id = None
    except Exception as exc:  # noqa: BLE001
        logger.exception("[plan %s] %s_order 抛异常", plan_id, action)
        _db.record_action(
            item_id=item_id,
            action_type=action,
            status="failed",
            request_payload=request_payload,
            error_text=f"{type(exc).__name__}: {exc}",
            triggered_by="auto",
            plan_id=plan_id,
        )
        atdb.mark_plan_failed(plan_id=plan_id, reason=f"{type(exc).__name__}: {exc}"[:200])
        return

    if not order_id:
        _db.record_action(
            item_id=item_id,
            action_type=action,
            status="failed",
            request_payload=request_payload,
            error_text=f"{action}_order 返回空 order_id",
            triggered_by="auto",
            plan_id=plan_id,
        )
        atdb.mark_plan_failed(plan_id=plan_id, reason="order returned empty id")
        return

    _db.record_action(
        item_id=item_id,
        action_type=action,
        status="submitted",
        order_id=str(order_id),
        request_payload=request_payload,
        triggered_by="auto",
        plan_id=plan_id,
    )
    atdb.mark_plan_fired(plan_id=plan_id, order_id=str(order_id))
    logger.info("[plan %s item %s] AUTO order submitted: order_id=%s", plan_id, item_id, order_id)


def _setup_logging() -> None:
    logs_dir = _PROJECT_ROOT / "logs"
    logs_dir.mkdir(exist_ok=True)
    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()
    fh = logging.handlers.RotatingFileHandler(
        logs_dir / "recommendation_auto_executor.log",
        maxBytes=20 * 1024 * 1024,
        backupCount=5,
    )
    fh.setFormatter(formatter)
    root.addHandler(fh)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(formatter)
    root.addHandler(sh)


def main() -> int:
    _setup_logging()
    logger.info("===== recommendation_auto_executor 启动 =====")
    logger.info("executor=%s profile=%s rate_limit=%s/min dry_run=%s killswitch=%s",
                _executor_label(), AUTO_EXECUTOR_PM_PROFILE, RATE_LIMIT_PER_MINUTE, DRY_RUN, KILLSWITCH)
    if KILLSWITCH:
        logger.warning("KILLSWITCH 已激活,executor 不会执行任何下单(连价格事件也会被 engine 内部限速 / 健康度门拦下)")

    if not atdb.acquire_singleton_lock():
        logger.error("已有另一个 auto_executor 实例在跑(advisory lock 被占),退出")
        return 1

    # 确保表/列存在(幂等)
    try:
        _db.init_tables()
    except Exception:  # noqa: BLE001
        logger.exception("init_tables 失败,继续")

    # 启动巡检:修复上次进程崩溃留下的 stale executing plan
    # (record_action 与 mark_plan_fired 之间的两段式回写若被打断,plan 会卡 executing)
    try:
        repair_summary = atdb.auto_repair_stale_executing_plans(timeout_minutes=5)
        if repair_summary["scanned"] > 0:
            logger.warning("启动 stale-executing 自动修复: %s", repair_summary)
        else:
            logger.info("启动 stale-executing 巡检: 无积压")
    except Exception:  # noqa: BLE001
        logger.exception("启动 stale-executing 自动修复失败,继续")

    engine = TriggerEngine(execute_fn=_execute, rate_capacity_per_minute=RATE_LIMIT_PER_MINUTE)
    engine.start()
    btc_1m_builder = _BTCOneMinuteCloseBuilder()

    # 手动延迟挂单表幂等建表
    try:
        _mpo.ensure_table()
        _eq.ensure_tables()
    except Exception:  # noqa: BLE001
        logger.exception("manual_pending/execution_quality ensure_table 失败,继续")

    _last_expiry_sweep = [0.0]

    def _resolve_size_at_fire(
        *,
        action: str,
        token_id: str,
        size_spec: dict,
        limit_price: float,
        parent_available_size: Optional[float] = None,
    ) -> tuple[float, str]:
        """根据 size_spec 在 fire 瞬间计算实际下单 shares,返回 (size, debug_info)。
        失败抛 ValueError(error_message)。
        """
        st = (size_spec or {}).get("type") or "shares"
        sv = float(size_spec.get("value") or 0)
        if sv <= 0:
            raise ValueError(f"size_spec.value={sv} 非法")
        parent_available = None
        if parent_available_size is not None:
            parent_available = max(0.0, float(parent_available_size))
            if action == "sell" and parent_available <= 0:
                raise ValueError("父单可用成交仓位为 0")

        def _cap_parent(size: float, dbg: str) -> tuple[float, str]:
            if action == "sell" and parent_available is not None and size > parent_available:
                return round(parent_available, 2), f"{dbg}; capped_by_parent={parent_available}"
            return round(size, 2), dbg

        if st == "shares":
            return _cap_parent(sv, f"shares={sv}")
        if st == "usdc":
            if limit_price <= 0:
                raise ValueError("usdc sizing 需要正 limit_price")
            return _cap_parent(sv / limit_price, f"usdc={sv}/price={limit_price}")
        if st == "pct_balance":
            try:
                bal_str = get_balance_allowance(profile=AUTO_EXECUTOR_PM_PROFILE)
                balance = float(bal_str.lstrip("$"))
            except Exception as exc:  # noqa: BLE001
                raise ValueError(f"取 USDC 余额失败: {exc}") from exc
            usdc_to_use = balance * sv / 100.0
            if usdc_to_use <= 0 or limit_price <= 0:
                raise ValueError(f"pct_balance 计算结果非法: balance={balance} pct={sv} price={limit_price}")
            return round(usdc_to_use / limit_price, 2), f"balance={balance}*{sv}%/price={limit_price}"
        if st == "pct_position":
            if parent_available is not None:
                return round(parent_available * sv / 100.0, 2), f"parent_available={parent_available}*{sv}%"
            try:
                positions = get_positions(profile=AUTO_EXECUTOR_PM_PROFILE)
            except Exception as exc:  # noqa: BLE001
                raise ValueError(f"取持仓失败: {exc}") from exc
            pos_shares = 0.0
            for p in positions or []:
                if str(p.get("asset") or p.get("token_id") or "") == token_id:
                    try:
                        pos_shares = float(p.get("size") or 0)
                    except (TypeError, ValueError):
                        pos_shares = 0.0
                    break
            if pos_shares <= 0:
                raise ValueError(f"无可卖持仓 (token_id={token_id[:10]}...)")
            return round(pos_shares * sv / 100.0, 2), f"position={pos_shares}*{sv}%"
        raise ValueError(f"未知 size_spec.type={st}")

    def _resolve_price_bounds(market_id: str) -> tuple[float, float, int]:
        """按市场真实 minimum_tick_size 返回 (min_price, max_price, price_digits)。

        Polymarket CLOB 合法价区间为 [tick, 1 - tick];tick 决定小数位数。
        取不到元数据时保守回退到 0.01 tick(即 [0.01, 0.99])。
        """
        tick = 0.01
        try:
            meta = get_market_metadata(market_id, profile=AUTO_EXECUTOR_PM_PROFILE)
            if meta and meta.get("minimum_tick_size") is not None:
                cand = float(meta["minimum_tick_size"])
                if cand > 0:
                    tick = cand
        except Exception:  # noqa: BLE001
            logger.warning("[_resolve_price] 取 tick_size 失败 market_id=%s,回退 tick=0.01", market_id)
        # 0.01->2, 0.001->3, 0.0001->4 ...
        price_digits = max(2, len(f"{tick:.10f}".rstrip("0").split(".")[1]))
        return tick, round(1.0 - tick, price_digits), price_digits

    def _resolve_price_at_fire(
        *,
        action: str,
        token_id: str,
        market_id: str,
        price_spec: dict,
        parent_fill_price: Optional[float] = None,
        fallback_price: float = 0.5,
    ) -> tuple[float, str]:
        """根据 price_spec 在 fire 瞬间计算 limit price,返回 (price, debug_info)。"""
        lo, hi, digits = _resolve_price_bounds(market_id)
        pt = (price_spec or {}).get("type") or "absolute"
        if pt == "absolute":
            v = float(price_spec.get("value") or fallback_price)
            return round(max(lo, min(hi, v)), digits), f"abs={v}"
        if pt == "market":
            offset = float(price_spec.get("offset") or 0.0)
            try:
                quotes = get_best_prices([token_id], profile=AUTO_EXECUTOR_PM_PROFILE)
            except Exception as exc:  # noqa: BLE001
                raise ValueError(f"取 best_prices 失败: {exc}") from exc
            q = quotes.get(token_id) or {}
            ref = q.get("best_ask") if action == "buy" else q.get("best_bid")
            if not ref or ref <= 0:
                raise ValueError(f"market mode 无法取到 best_{'ask' if action=='buy' else 'bid'}")
            computed = round(float(ref) + offset, digits)
            return max(lo, min(hi, computed)), f"market:{'ask' if action=='buy' else 'bid'}={ref}+{offset}"
        if pt == "cost_pct":
            if parent_fill_price is None or parent_fill_price <= 0:
                raise ValueError("cost_pct price 需要 parent_fill_price")
            pct = float(price_spec.get("value") or 0)
            computed = round(parent_fill_price * (1.0 + pct / 100.0), digits)
            return max(lo, min(hi, computed)), f"cost={parent_fill_price}*(1+{pct}%)"
        raise ValueError(f"未知 price_spec.type={pt}")

    def _extract_fill_snapshot(
        order_detail: Optional[dict],
        *,
        fallback_price: float,
    ) -> tuple[Optional[float], Optional[float], Optional[float]]:
        """从 CLOB order detail 提取真实成交快照: (avg_price, matched_shares, matched_usdc)。"""
        if not isinstance(order_detail, dict):
            return None, None, None
        try:
            matched = float(order_detail.get("size_matched") or order_detail.get("matched_size") or 0.0)
        except (TypeError, ValueError):
            matched = 0.0
        try:
            price = float(order_detail.get("price") or fallback_price)
        except (TypeError, ValueError):
            price = fallback_price
        if matched <= 0:
            return price, 0.0, 0.0
        return price, matched, matched * price

    def _refresh_manual_pending_parent_fills() -> None:
        """刷新有 pending 子档的父单真实成交数量；未成交父单不会激活子单。"""
        try:
            parents = _mpo.list_fired_parents_with_pending_children(limit=50)
        except Exception:  # noqa: BLE001
            logger.exception("manual_pending parent fill refresh list 失败")
            return
        for parent in parents:
            order_id = parent.get("fired_order_id")
            if not order_id:
                continue
            detail = get_order_detail(str(order_id), profile=AUTO_EXECUTOR_PM_PROFILE)
            if not detail:
                continue
            price, matched, matched_usdc = _extract_fill_snapshot(
                detail,
                fallback_price=float(parent.get("fill_price") or parent.get("price") or 0.5),
            )
            try:
                _mpo.update_order_fill_snapshot(
                    int(parent["id"]),
                    fill_price=price,
                    fill_size_shares=matched,
                    fill_size_usdc=matched_usdc,
                )
            except Exception:  # noqa: BLE001
                logger.exception("manual_pending parent fill refresh update 失败 id=%s", parent.get("id"))

    def _process_manual_pending(
        btc_price: Optional[float] = None,
        share_prices: Optional[dict[str, float]] = None,
    ) -> None:
        _refresh_manual_pending_parent_fills()
        try:
            triggered = _mpo.fetch_triggered_orders(btc_price, share_prices=share_prices)
        except Exception:  # noqa: BLE001
            logger.exception("manual_pending fetch_triggered 失败")
            return
        for order in triggered:
            order_id = order.get('id')
            try:
                claimed = _mpo.try_claim_order(order_id)
            except Exception:  # noqa: BLE001
                logger.exception("manual_pending claim 失败 id=%s", order_id)
                continue
            if not claimed:
                continue  # 已被别人/前一次 tick claim

            action = claimed['action']
            token_id = claimed['token_id']
            market_id = claimed['market_id']
            size_spec = claimed.get('size_spec') or {"type": "shares", "value": claimed.get('size') or 0}
            price_spec = claimed.get('price_spec')
            if not price_spec:
                # 兼容老路径:trigger_market_offset 走 sell 市价;否则用 absolute price
                extra = claimed.get('extra') or {}
                legacy_offset = extra.get('trigger_market_offset') if isinstance(extra, dict) else None
                if legacy_offset is not None:
                    price_spec = {"type": "market", "offset": float(legacy_offset)}
                else:
                    price_spec = {"type": "absolute", "value": float(claimed.get('price') or 0.5)}

            parent_ctx = None
            parent_available_size = None
            parent_fill_price = order.get('_parent_fill_price')
            if claimed.get("parent_pending_id") is not None:
                parent_ctx = _mpo.get_parent_execution_context(int(order_id))
                if parent_ctx:
                    parent_fill_price = parent_ctx.get("parent_fill_price") or parent_fill_price
                    parent_available_size = float(parent_ctx.get("available_size_shares") or 0.0)

            # 1. 先算 limit price (usdc/pct_balance sizing 需要)
            try:
                limit_price, price_dbg = _resolve_price_at_fire(
                    action=action,
                    token_id=token_id,
                    market_id=market_id,
                    price_spec=price_spec,
                    parent_fill_price=parent_fill_price,
                    fallback_price=float(claimed.get('price') or 0.5),
                )
            except ValueError as ve:
                logger.warning("[manual_pending %s] price 解析失败: %s", order_id, ve)
                _mpo.mark_order_failed(order_id, error_message=f"price spec: {ve}")
                continue

            # 2. 再算 size
            try:
                size, size_dbg = _resolve_size_at_fire(
                    action=action,
                    token_id=token_id,
                    size_spec=size_spec,
                    limit_price=limit_price,
                    parent_available_size=parent_available_size,
                )
            except ValueError as ve:
                logger.warning("[manual_pending %s] size 解析失败: %s", order_id, ve)
                _mpo.mark_order_failed(order_id, error_message=f"size spec: {ve}")
                continue

            if size <= 0:
                _mpo.mark_order_failed(order_id, error_message=f"resolved size={size}")
                continue

            pre_fire_quote = {}
            try:
                pre_fire_quote = (get_best_prices([token_id], profile=AUTO_EXECUTOR_PM_PROFILE) or {}).get(token_id) or {}
            except Exception:  # noqa: BLE001
                logger.exception("[manual_pending %s] execution quote 快照失败,继续下单", order_id)

            logger.info(
                "[manual_pending %s] FIRE action=%s kind=%s btc=%s plan=%s parent=%s price=%s (%s) size=%s (%s)",
                order_id, action, claimed.get('trigger_kind'), btc_price,
                claimed.get('plan_id'), claimed.get('parent_pending_id'),
                limit_price, price_dbg, size, size_dbg,
            )

            if DRY_RUN:
                logger.info("[manual_pending %s] DRY-RUN 不真实下单", order_id)
                _mpo.mark_order_failed(order_id, error_message="dry-run, not executed")
                continue
            try:
                if action == 'buy':
                    fired_id = buy_order(
                        market_id=market_id,
                        token_id=token_id,
                        price=limit_price,
                        size=size,
                        profile=AUTO_EXECUTOR_PM_PROFILE,
                    )
                else:
                    fired_id = sell_order(
                        market_id=market_id,
                        token_id=token_id,
                        price=limit_price,
                        size=size,
                        profile=AUTO_EXECUTOR_PM_PROFILE,
                        order_type=OrderType.GTC,
                    )
            except Exception as exc:  # noqa: BLE001
                logger.exception("[manual_pending %s] 下单异常", order_id)
                _mpo.mark_order_failed(order_id, error_message=f"{type(exc).__name__}: {exc}")
                continue
            if not fired_id:
                err_detail = get_last_order_error() or f"{action}_order returned empty id"
                _mpo.mark_order_failed(order_id, error_message=err_detail)
                continue
            detail = get_order_detail(str(fired_id), profile=AUTO_EXECUTOR_PM_PROFILE)
            fill_price, fill_size, fill_usdc = _extract_fill_snapshot(detail, fallback_price=limit_price)
            # fill_price 用订单限价/成交快照作为子档 cost basis；fill_size=0 表示父单尚未真实成交。
            fired_row = _mpo.mark_order_fired(
                order_id,
                fired_order_id=str(fired_id),
                fill_price=fill_price or limit_price,
                fill_size_shares=fill_size,
                fill_size_usdc=fill_usdc,
            )
            try:
                execution_row = dict(claimed)
                if fired_row:
                    execution_row.update(fired_row)
                for k in ("_resolved_threshold", "_parent_fill_price", "_parent_fill_size_shares"):
                    if k in order:
                        execution_row[k] = order[k]
                _eq.record_manual_pending_execution(
                    pending_order=execution_row,
                    fired_order_id=str(fired_id),
                    limit_price=limit_price,
                    fill_price=fill_price or limit_price,
                    fill_size_shares=fill_size,
                    fill_size_usdc=fill_usdc,
                    price_spec=price_spec,
                    size_spec=size_spec,
                    price_debug=price_dbg,
                    size_debug=size_dbg,
                    pre_fire_quote=pre_fire_quote,
                    btc_price=btc_price,
                    share_prices=share_prices,
                    profile=AUTO_EXECUTOR_PM_PROFILE,
                )
            except Exception:  # noqa: BLE001
                logger.exception("[manual_pending %s] execution quality 记录失败,不影响已提交订单", order_id)
            logger.info(
                "[manual_pending %s] DONE order_id=%s fill_price=%s fill_size=%s",
                order_id, fired_id, fill_price or limit_price, fill_size,
            )

    def _on_btc(payload: dict[str, Any]) -> None:
        try:
            price = float(payload.get("last_price"))
        except (TypeError, ValueError):
            return
        try:
            event_ms = int(payload.get("timestamp") or int(time.time() * 1000))
        except (TypeError, ValueError):
            event_ms = int(time.time() * 1000)
        try:
            # tick 只用于 executor 健康度与 immediate 计划；BTC 阈值单改用 1m close 确认。
            engine.enqueue_btc_tick(price, payload.get("update_time"))
        except (TypeError, ValueError):
            pass
        closed = btc_1m_builder.update(price=price, event_ms=event_ms)
        if closed:
            close_price = float(closed["close"])
            closed_at = float(closed["close_time_ms"]) / 1000.0
            engine.enqueue_btc_1m_close(close_price, closed_at)
            logger.info(
                "BTC 1m close 确认: close=%s high=%s low=%s close_time=%s",
                close_price,
                closed["high"],
                closed["low"],
                int(closed["close_time_ms"]),
            )
            _process_manual_pending(btc_price=close_price)
        # 每 60s 扫一次过期 pending + 卡死 executing
        now_ts = time.time()
        if now_ts - _last_expiry_sweep[0] > 60:
            _last_expiry_sweep[0] = now_ts
            try:
                n = _mpo.expire_overdue_orders()
                if n:
                    logger.info("manual_pending 过期清理: %s", n)
            except Exception:  # noqa: BLE001
                logger.exception("manual_pending expire_overdue_orders 失败")
            try:
                stale_report = _mpo.repair_stale_executing_orders(
                    timeout_minutes=int(os.getenv("MANUAL_PENDING_STALE_EXECUTING_MIN", "10"))
                )
                if stale_report.get("marked_failed"):
                    logger.warning(
                        "manual_pending stale-executing 告警: scanned=%s marked_failed=%s ids=%s",
                        stale_report.get("scanned"),
                        stale_report.get("marked_failed"),
                        stale_report.get("ids"),
                    )
            except Exception:  # noqa: BLE001
                logger.exception("manual_pending repair_stale_executing_orders 失败")
            try:
                snap_report = _eq.capture_due_snapshots(
                    get_best_prices_fn=lambda token_ids: get_best_prices(
                        token_ids,
                        profile=AUTO_EXECUTOR_PM_PROFILE,
                    )
                )
                if snap_report.get("captured") or snap_report.get("failed") or snap_report.get("expired"):
                    logger.info("execution_quality 快照采集: %s", snap_report)
            except Exception:  # noqa: BLE001
                logger.exception("execution_quality capture_due_snapshots 失败")

    # ============ share 价轮询线程 ============
    # 5s 一轮:收集 share_abs / share_cost_pct 类挂单的 token_id,批量取 best_bid/ask,
    # 取中间价作为 share price 输入,触发后走与 BTC 相同的 _process_manual_pending 路径。
    SHARE_POLL_INTERVAL = float(os.getenv("MANUAL_PENDING_SHARE_POLL_SEC", "5"))

    def _share_poll_loop() -> None:
        logger.info("manual_pending share-price 轮询启动 interval=%ss", SHARE_POLL_INTERVAL)
        while not stop["flag"]:
            try:
                token_ids = _mpo.collect_active_share_token_ids()
                share_prices: dict[str, float] = {}
                if token_ids:
                    quotes = get_best_prices(token_ids, profile=AUTO_EXECUTOR_PM_PROFILE)
                    for tid, q in (quotes or {}).items():
                        bid = (q or {}).get("best_bid")
                        ask = (q or {}).get("best_ask")
                        if bid and ask and bid > 0 and ask > 0:
                            share_prices[tid] = (float(bid) + float(ask)) / 2.0
                        elif bid:
                            share_prices[tid] = float(bid)
                        elif ask:
                            share_prices[tid] = float(ask)
                # 始终调用 _process_manual_pending:
                #  - 有 share_prices: 评估 share_abs / share_cost_pct
                #  - 无 share_prices: 仍可触发 time_after_parent_fill (纯时间,不依赖价格)
                _process_manual_pending(share_prices=share_prices if share_prices else None)
            except Exception:  # noqa: BLE001
                logger.exception("share-price 轮询异常")
            # 用 sleep 而不是 Event.wait 简化(stop 时最多多等 SHARE_POLL_INTERVAL)
            for _ in range(int(max(1, SHARE_POLL_INTERVAL))):
                if stop["flag"]:
                    break
                time.sleep(1)
        logger.info("manual_pending share-price 轮询退出")

    def _immediate_listen_loop() -> None:
        """LISTEN manual_pending_immediate: dashboard 下 immediate 单即被唤醒,
        无需等 5s 轮询。用独立长连接(不占连接池),断线自动重连;
        任何异常都退化到 share-poll 轮询兜底,不影响正确性。
        """
        import psycopg2
        from config import PG_DSN
        channel = _mpo.IMMEDIATE_NOTIFY_CHANNEL
        logger.info("manual_pending immediate LISTEN 启动 channel=%s", channel)
        while not stop["flag"]:
            conn = None
            try:
                conn = psycopg2.connect(PG_DSN)
                conn.autocommit = True
                with conn.cursor() as cur:
                    cur.execute(f'LISTEN "{channel}"')
                logger.info("immediate LISTEN 已连接")
                while not stop["flag"]:
                    if select.select([conn], [], [], 5) == ([], [], []):
                        continue  # 5s 超时,回头检查 stop 标志
                    conn.poll()
                    had = bool(conn.notifies)
                    conn.notifies.clear()
                    if had:
                        logger.info("收到 immediate NOTIFY,立即处理 manual_pending")
                        try:
                            _process_manual_pending()
                        except Exception:  # noqa: BLE001
                            logger.exception("immediate NOTIFY 处理 manual_pending 失败")
            except Exception:  # noqa: BLE001
                if not stop["flag"]:
                    logger.exception("immediate LISTEN 连接异常,3s 后重连")
                    time.sleep(3)
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass
        logger.info("manual_pending immediate LISTEN 退出")

    watcher = BinanceBTCPriceWatcher(symbol="btcusdt", callback=_on_btc)
    watcher.start()

    stop = {"flag": False}

    _threading = __import__("threading")
    share_thread = _threading.Thread(target=_share_poll_loop, name="mpo-share-poll", daemon=True)
    share_thread.start()

    immediate_thread = _threading.Thread(target=_immediate_listen_loop, name="mpo-immediate-listen", daemon=True)
    immediate_thread.start()

    def _handle_signal(signum, frame):  # noqa: ARG001
        logger.info("收到信号 %s,准备退出", signum)
        stop["flag"] = True

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    try:
        while not stop["flag"]:
            time.sleep(2)
            if int(time.time()) % 60 == 0:
                logger.info("heartbeat: %s", engine.stats())
    finally:
        try:
            watcher.stop()
        except Exception:  # noqa: BLE001
            logger.exception("watcher.stop 异常")
        try:
            engine.stop()
        except Exception:  # noqa: BLE001
            logger.exception("engine.stop 异常")
        atdb.release_singleton_lock()
        logger.info("===== recommendation_auto_executor 已退出 =====")
    return 0


if __name__ == "__main__":
    sys.exit(main())
