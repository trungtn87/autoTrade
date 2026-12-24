"""Comprehensive safety & parity tests for GUARD17 LIVE Execution Guard (mock exchange/store).

Covers all 15 execution safety scenarios required before LIVE deployment:
- Registry & L2 hash parity (43/17/26, canonical keys, rollback V2_1 intact)
- M0 passthrough & SHADOW mode non-interference
- M1 BUY/SELL FOMO veto
- M2 WAIT_CONFIRM persistence, confirm pass/fail, and stale expiry
- M3 PULLBACK_LIMIT tick-safe placement, full fill, partial fill immediate protection,
  incremental partial fills, TTL expiry, INV_A invalidation, duplicate blocking,
  POST timeout -> RECONCILIATION_REQUIRED, restart recovery, cancel/fill race,
  protection failure isolation without strategy halt, and safe rollback.
"""
from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
import pytest

from autotrade_v3.execution_guard import (
    GUARD17_MODES,
    build_guard17_entries,
    compute_guard17_registry_hash,
    round_limit_price_to_tick,
)
from autotrade_v3.live.config import V3Settings
from autotrade_v3.live.l3_execution import L3Executor, V3Signal
from autotrade_v3.live.l3_guard import ExecutionGuardLive, guard_client_order_id
from autotrade_v3.live.l4_control import ControlLog, L4Reader
from autotrade_v3.live.l5_alert import L5Alert
from autotrade_v3.live.store import MemoryStore
from autotrade_v3.live.strategy_registry import (
    DEFAULT_REGISTRY,
    REGISTRY_PLUS43_GUARD17,
    REGISTRY_PLUS43_V2_1,
    REGISTRY_PLUS49_GUARD17,
    load_registry,
)
from autotrade_v3.live.tests.fakes import PRICE, FakeBingX, RecordingSender
from autotrade_v3.live.transport import BingXApiError

M15_MS = 900_000
BASE_OPEN_MS = 1_767_312_000_000  # 2026-01-02T00:00:00Z


class GuardFakeBingX(FakeBingX):
    """FakeBingX extended with place_limit_entry and partial/incremental/race controls."""

    def __init__(self) -> None:
        super().__init__()
        self.limit_posts: list[dict[str, Any]] = []
        self.limit_post_mode: str = "ok"  # ok | timeout | reject | prefilled_timeout
        self.last_limit_oid: str | None = None

    def place_limit_entry(self, symbol, side, qty, limit_price, leverage, client_order_id=None, price_precision=None, *, tp_price, sl_price):
        tick = 10.0 ** (-int(price_precision)) if price_precision is not None else 0.1
        params = {
            "symbol": symbol,
            "side": side,
            "positionSide": "LONG" if side == "BUY" else "SHORT",
            "type": "LIMIT",
            "quantity": self.fmt_qty(qty),
            "price": str(round_limit_price_to_tick(float(limit_price), symbol, side, tick_size=tick)),
            "clientOrderId": client_order_id,
            "leverage": leverage,
            "takeProfit": {"type": "TAKE_PROFIT_MARKET", "stopPrice": tp_price},
            "stopLoss": {"type": "STOP_MARKET", "stopPrice": sl_price},
        }
        self.limit_posts.append(params)
        if self.limit_post_mode == "reject":
            raise BingXApiError("101204", "Margin insufficient", "/openApi/swap/v2/trade/order", params)
        if self.limit_post_mode == "timeout":
            raise RuntimeError("ReadTimeout on POST LIMIT")
        order = self._create(params, "NEW")
        order["price"] = params["price"]
        order["executedQty"] = "0"
        order["avgPrice"] = "0"
        self.last_limit_oid = order["orderId"]
        if self.limit_post_mode == "prefilled_timeout":
            self.simulate_limit_fill(order["orderId"], executed_qty=params["quantity"], avg_price=params["price"])
            raise RuntimeError("ReadTimeout after BingX accepted & filled LIMIT")
        return {"code": 0, "data": {"order": {"orderId": order["orderId"], "clientOrderId": client_order_id}}}

    def cancel_order(self, symbol, order_id=None, client_order_id=None):
        # A partially filled LIMIT may cancel its remaining unfilled quantity.
        oid = order_id or self.by_client.get(client_order_id or "")
        order = self.orders.get(str(oid))
        if order and order["status"] == "PARTIALLY_FILLED" and getattr(self, "cancel_mode", "ok") == "ok":
            order["status"] = "CANCELED"
            return {"code": 0, "data": {"order": {"orderId": str(oid), "status": "CANCELED"}}}
        return super().cancel_order(symbol, order_id=oid, client_order_id=client_order_id)

    def simulate_limit_fill(self, oid: str, *, executed_qty: str, avg_price: str, status: str = "FILLED") -> None:
        o = self.orders[oid]
        o["executedQty"] = executed_qty
        o["avgPrice"] = avg_price
        o["status"] = status
        # Mock exchange-native attached children, not separate engine POSTs.
        post = next(p for p in self.limit_posts if p["clientOrderId"] == o["clientOrderId"])
        for field in ("stopLoss", "takeProfit"):
            leg = post[field]
            if field not in o:
                child = self._create({"symbol": o["symbol"], "side": "SELL" if o["side"] == "BUY" else "BUY",
                                      "positionSide": o["positionSide"], "type": leg["type"],
                                      "quantity": executed_qty, "stopPrice": str(leg["stopPrice"])}, "NEW")
                o[field] = {"orderId": child["orderId"]}
            child = self.orders[o[field]["orderId"]]
            child["origQty"] = executed_qty
            if self.leg_mode.get("STOP_MARKET") == "reject":
                child["status"] = "REJECTED" if field == "stopLoss" else "CANCELED"


def _make_m15_df(
    n: int = 40,
    *,
    fomo_last_bar: bool = False,
    adverse_wick: bool = False,
    side: str = "BUY",
    confirm_bar_pass: bool | None = None,
    inv_a_cross: bool = False,
) -> pd.DataFrame:
    """Build deterministic synthetic M15 OHLCV series ending with optional FOMO spike or follow-up."""
    rows = []
    base = 100.0 if side == "BUY" else 100.0
    for i in range(n):
        open_ms = BASE_OPEN_MS + i * M15_MS
        close_ms = open_ms + M15_MS - 1
        # Quiet baseline bars: range=1.0, vol=100
        if i % 2 == 0:
            o, h, l, c, v = base, base + 0.6, base - 0.4, base + 0.2, 100.0
        else:
            o, h, l, c, v = base + 0.2, base + 0.6, base - 0.4, base, 100.0
        rows.append((open_ms, close_ms, o, h, l, c, v))

    if fomo_last_bar:
        # Huge last closed M15 candle in signal direction (>= 3.5x ATR, strong volume & EMA dist)
        i = n - 1
        open_ms = BASE_OPEN_MS + i * M15_MS
        close_ms = open_ms + M15_MS - 1
        if side == "BUY":
            close_px = 103.6 if adverse_wick else 107.6  # adverse upper wick = (108-103.6)/8.2 = 0.537 >= 0.45
            rows[i] = (open_ms, close_ms, 100.0, 108.0, 99.8, close_px, 500.0)
        else:
            close_px = 96.4 if adverse_wick else 92.4    # adverse lower wick = (96.4-92.0)/8.2 = 0.537 >= 0.45
            rows[i] = (open_ms, close_ms, 100.0, 100.2, 92.0, close_px, 500.0)

    if confirm_bar_pass is not None or inv_a_cross:
        # Append one additional M15 bar after spike (at index n)
        i = n
        open_ms = BASE_OPEN_MS + i * M15_MS
        close_ms = open_ms + M15_MS - 1
        if inv_a_cross:
            if side == "BUY":
                rows.append((open_ms, close_ms, 102.0, 102.5, 98.5, 99.0, 150.0))  # closes < cluster_low (99.8)
            else:
                rows.append((open_ms, close_ms, 98.0, 101.0, 97.5, 100.8, 150.0))  # closes > cluster_high (100.2)
        elif confirm_bar_pass:
            # Healthy directional close holding >= 50% with tiny adverse wick (< 0.45)
            if side == "BUY":
                rows.append((open_ms, close_ms, 104.8, 105.1, 104.6, 105.05, 120.0))
            else:
                rows.append((open_ms, close_ms, 95.2, 95.4, 94.9, 94.95, 120.0))
        else:
            px = 102.0 if side == "BUY" else 98.0
            rows.append((open_ms, close_ms, px, px + 0.3, px - 0.3, px, 120.0))

    df = pd.DataFrame(rows, columns=["open_time", "close_time", "open", "high", "low", "close", "volume"])
    return df


def _make_guard_env(
    *,
    execution_mode: str = "live",
    enabled: bool = True,
    override: str = "",
    clock_ref: list[int] | None = None,
):
    s = V3Settings(
        symbols=("BTC-USDT", "ETH-USDT"),
        bingx_api_key="mock",
        bingx_api_secret="mock",
        database_url="",
        discord_enabled=True,
        discord_webhook_btc="https://mock.local/btc",
        discord_webhook_eth="https://mock.local/eth",
        discord_webhook_error="https://mock.local/err",
        strategy_registry=REGISTRY_PLUS43_GUARD17,
        execution_guard_enabled=enabled,
        execution_guard_mode=execution_mode,
        execution_guard_strategy_override=override,
        notional_usdt=100.0,
        leverage=50,
    )
    reg = load_registry(REGISTRY_PLUS43_GUARD17)
    store = MemoryStore()
    client = GuardFakeBingX()
    sender = RecordingSender()
    alert = L5Alert(
        enabled=True,
        webhook_btc=s.discord_webhook_btc,
        webhook_eth=s.discord_webhook_eth,
        webhook_error=s.discord_webhook_error,
        store=store,
        sender=sender,
        synchronous=True,
    )
    control = ControlLog(store, alert)
    reader = L4Reader(client, store, control, confirm_attempts=2, confirm_sleep_sec=0, background=False)
    executor = L3Executor(
        s, client, store, reader, control, alert,
        protection_confirm_attempts=2, protection_confirm_sleep_sec=0,
        late_verify_attempts=0, late_verify_sleep_sec=0,
    )
    now_ref = clock_ref if clock_ref is not None else [BASE_OPEN_MS + 40 * M15_MS]
    guard = ExecutionGuardLive(
        settings=s,
        registry=reg,
        executor=executor,
        client=client,
        store=store,
        reader=reader,
        control=control,
        alert=alert,
        clock_ms=lambda: now_ref[0],
        poll_sleep_sec=0.01,
    )
    return s, reg, store, client, executor, guard, now_ref


def _sig_for(reg, symbol: str, combo: int, side: str = "BUY", close_ms: int | None = None, entry: float = 107.6) -> V3Signal:
    spec = reg.get(symbol, combo)
    assert spec is not None
    c_ms = close_ms if close_ms is not None else (BASE_OPEN_MS + 40 * M15_MS - 1)
    tp = entry * (1 + spec.tp_pct) if side == "BUY" else entry * (1 - spec.tp_pct)
    sl = entry * (1 - spec.sl_pct) if side == "BUY" else entry * (1 + spec.sl_pct)
    return V3Signal(
        event_id=f"{symbol}|{spec.native_timeframe}|{spec.token}|{side}|{c_ms}",
        symbol=symbol,
        combo=combo,
        combo_name=spec.token,
        side=side,
        timeframe=spec.native_timeframe,
        close_time=c_ms,
        entry=entry,
        tp=tp,
        sl=sl,
        tp_pct=spec.tp_pct,
        sl_pct=spec.sl_pct,
        registry_version=reg.version,
        spec_hash=spec.spec_hash,
        signal_variant=spec.signal_variant,
    )


# ------------------------------------------------------------------
# 1 & 2. Registry invariants, canonical keys, L2 spec hash preservation
# ------------------------------------------------------------------
def test_registry_43_17_26_invariants_and_l2_signal_spec_unchanged() -> None:
    assert DEFAULT_REGISTRY == "V3_LIVE_49_PLUS49_GUARD17_V2"  # PR 2a: V2 default, V1 kept for rollback
    reg_g17 = load_registry(REGISTRY_PLUS43_GUARD17)
    reg_old = load_registry(REGISTRY_PLUS43_V2_1)
    assert len(reg_g17.combos) == 43
    assert len(reg_old.combos) == 43
    # PLUS61 PR1 (lab 330602e): exactly these 12 combos carry lab-updated TP/SL; every other spec is identical to V2_1.
    PLUS61_PR1_TPSL_CHANGED = {
        ("BTC-USDT", 4), ("BTC-USDT", 6), ("BTC-USDT", 7), ("BTC-USDT", 10), ("BTC-USDT", 101), ("BTC-USDT", 31020),
        ("ETH-USDT", 103), ("ETH-USDT", 104), ("ETH-USDT", 105), ("ETH-USDT", 31009), ("ETH-USDT", 31014), ("ETH-USDT", 31015),
    }
    old_by_key = {(c.symbol, c.combo_id): c.signal_spec() for c in reg_old.combos}
    changed = {(c.symbol, c.combo_id) for c in reg_g17.combos if c.signal_spec() != old_by_key[(c.symbol, c.combo_id)]}
    assert changed == PLUS61_PR1_TPSL_CHANGED
    guarded = [c for c in reg_g17.combos if c.guard_mode != "M0"]
    m0 = [c for c in reg_g17.combos if c.guard_mode == "M0"]
    assert len(guarded) == 17 and len(m0) == 26
    assert reg_g17.summary()["guard_modes"] == {k: v for k, v in GUARD17_MODES.items() if v != "M0"}
    entries = build_guard17_entries([
        {
            "symbol": c.symbol, "combo_id": c.combo_id, "combo_name": c.token,
            "timeframe": c.native_timeframe,
            "source_group": "TV20" if 31001 <= c.combo_id <= 31099 else "PRUNE23",
            "tp_pct": c.tp_pct, "sl_pct": c.sl_pct,
        }
        for c in reg_g17.combos
    ])
    expected_hash = compute_guard17_registry_hash(entries)
    assert reg_g17.guard_registry_hash == expected_hash
    assert reg_g17.guard_registry_hash == "b1066b1b9517422fcd76c116e3d6fcc6d42ede2ea800db4a752d2f3dd748e97a"
    # Canonical key distinguishes BTC-USDT/101 vs ETH-USDT/101 and TV30 vs M0
    assert reg_g17.get("BTC-USDT", 101).guard_mode == "M3"
    assert reg_g17.get("ETH-USDT", 101).guard_mode == "M3"
    assert reg_g17.get("ETH-USDT", 102).guard_mode == "M2"
    assert reg_g17.get("BTC-USDT", 104).guard_mode == "M0"
    assert ("ETH-USDT/31030" in GUARD17_MODES)


# ------------------------------------------------------------------
# 3 & 4. M0 passthrough & SHADOW mode
# ------------------------------------------------------------------
def test_m0_passthrough_and_shadow_mode_do_not_alter_execution() -> None:
    # M0 strategy ignores FOMO even in live mode
    _, reg, store, client, _, guard, _ = _make_guard_env(execution_mode="live")
    df_fomo = _make_m15_df(40, fomo_last_bar=True, side="BUY")
    close_ms = int(df_fomo["close_time"].iloc[-1])
    sig_m0 = _sig_for(reg, "BTC-USDT", 104, "BUY", close_ms=close_ms)  # C14 BTC is M0
    t = guard.submit(sig_m0, candles_df=df_fomo)
    if t is not None:
        t.join(timeout=5)
    assert len(client.entry_posts) == 1
    assert len(client.limit_posts) == 0
    assert store.list_guard_orders() == []

    # SHADOW mode logs M3 telemetry but routes entry straight to M0 L3Executor
    _, reg2, store2, client2, _, guard2, _ = _make_guard_env(execution_mode="shadow")
    sig_m3 = _sig_for(reg2, "BTC-USDT", 101, "BUY", close_ms=close_ms)
    t2 = guard2.submit(sig_m3, candles_df=df_fomo)
    if t2 is not None:
        t2.join(timeout=5)
    assert len(client2.entry_posts) == 1
    assert len(client2.limit_posts) == 0
    rows = store2.list_guard_orders()
    assert len(rows) == 1
    assert rows[0]["execution_mode"] == "shadow"
    assert rows[0]["order_status"] == "SHADOW_LOGGED"
    assert rows[0]["guard_decision"] == "SHADOW_PENDING_LIMIT"


# ------------------------------------------------------------------
# 5. M1 BUY and SELL veto + non-FOMO pass
# ------------------------------------------------------------------
@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_m1_veto_blocks_fomo_and_allows_normal_candle(side: str) -> None:
    _, reg, store, client, _, guard, _ = _make_guard_env(execution_mode="live")
    df_fomo = _make_m15_df(40, fomo_last_bar=True, adverse_wick=True, side=side)
    close_ms = int(df_fomo["close_time"].iloc[-1])
    # ETH/TV07 (31007) is M1: FOMO + adverse_wick >= 0.45 -> VETO
    s_veto = _sig_for(reg, "ETH-USDT", 31007, side, close_ms=close_ms, entry=103.6 if side == "BUY" else 96.4)
    res = guard.submit(s_veto, candles_df=df_fomo)
    assert res is None
    assert len(client.entry_posts) == 0
    row = store.get_guard_order(s_veto.event_id)
    assert row is not None and row["guard_decision"] == "VETO" and row["order_status"] == "CANCELLED"

    # FOMO with small wick (< 0.45) passes cleanly (FOMO_WICK_OK)
    df_wick_ok = _make_m15_df(40, fomo_last_bar=True, adverse_wick=False, side=side)
    close_wick_ok = int(df_wick_ok["close_time"].iloc[-1])
    s_wick_ok = _sig_for(reg, "ETH-USDT", 31007, side, close_ms=close_wick_ok, entry=107.6 if side == "BUY" else 92.4)
    t_wk = guard.submit(s_wick_ok, candles_df=df_wick_ok)
    if t_wk is not None:
        t_wk.join(timeout=5)
    assert len(client.entry_posts) == 1

    # Non-FOMO candle executes immediately (distinct close_time -> distinct event_id)
    df_ok = _make_m15_df(41, fomo_last_bar=False, side=side)
    close_ok = int(df_ok["close_time"].iloc[-1])
    s_ok = _sig_for(reg, "ETH-USDT", 31007, side, close_ms=close_ok, entry=100.0)
    t = guard.submit(s_ok, candles_df=df_ok)
    if t is not None:
        t.join(timeout=5)
    assert len(client.entry_posts) == 2


# ------------------------------------------------------------------
# 6. M2 persistent WAIT_CONFIRM, confirm pass/fail, and stale expiry
# ------------------------------------------------------------------
def test_m2_wait_confirm_pass_fail_and_stale_expiry() -> None:
    # Confirm PASS
    _, reg, store, client, _, guard, now_ref = _make_guard_env(execution_mode="live")
    df0 = _make_m15_df(40, fomo_last_bar=True, side="BUY")
    close_ms = int(df0["close_time"].iloc[-1])
    sig_m2 = _sig_for(reg, "ETH-USDT", 102, "BUY", close_ms=close_ms)  # ETH C12 is M2
    assert guard.submit(sig_m2, candles_df=df0) is None
    assert store.get_guard_order(sig_m2.event_id)["order_status"] == "WAIT_CONFIRM"
    assert len(client.entry_posts) == 0

    df_pass = _make_m15_df(40, fomo_last_bar=True, side="BUY", confirm_bar_pass=True)
    now_ref[0] = int(df_pass["close_time"].iloc[-1]) + 100
    guard.on_closed_candle("ETH-USDT", df_pass)
    import time
    deadline = time.time() + 5.0
    while time.time() < deadline and len(client.entry_posts) == 0:
        time.sleep(0.02)
    assert len(client.entry_posts) == 1
    assert store.get_guard_order(sig_m2.event_id)["order_status"] == "FILLED"

    # Confirm FAIL -> CANCELLED
    _, reg2, store2, client2, _, guard2, now2 = _make_guard_env(execution_mode="live")
    sig2 = _sig_for(reg2, "ETH-USDT", 102, "BUY", close_ms=close_ms)
    guard2.submit(sig2, candles_df=df0)
    df_fail = _make_m15_df(40, fomo_last_bar=True, side="BUY", confirm_bar_pass=False)
    now2[0] = int(df_fail["close_time"].iloc[-1]) + 100
    guard2.on_closed_candle("ETH-USDT", df_fail)
    assert len(client2.entry_posts) == 0
    assert store2.get_guard_order(sig2.event_id)["order_status"] == "CANCELLED"

    # Stale EXPIRY
    _, reg3, store3, client3, _, guard3, now3 = _make_guard_env(execution_mode="live")
    sig3 = _sig_for(reg3, "ETH-USDT", 102, "BUY", close_ms=close_ms)
    guard3.submit(sig3, candles_df=df0)
    now3[0] = close_ms + 3 * M15_MS
    guard3.on_closed_candle("ETH-USDT", df_pass)
    assert len(client3.entry_posts) == 0
    assert store3.get_guard_order(sig3.event_id)["order_status"] == "EXPIRED"


# ------------------------------------------------------------------
# 7, 8. M3 Pullback Limit placement, full fill, partial & incremental fills
# ------------------------------------------------------------------
@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_m3_pullback_limit_full_fill_and_price_bound(side: str) -> None:
    _, reg, store, client, _, guard, _ = _make_guard_env(execution_mode="live")
    df0 = _make_m15_df(40, fomo_last_bar=True, side=side)
    close_ms = int(df0["close_time"].iloc[-1])
    entry = 107.6 if side == "BUY" else 92.4
    sig_m3 = _sig_for(reg, "BTC-USDT", 101, side, close_ms=close_ms, entry=entry)

    # First reconcile stays PENDING_LIMIT (NEW on BingX)
    t = guard.submit(sig_m3, candles_df=df0)
    assert t is not None
    t.join(timeout=5)
    assert len(client.limit_posts) == 1
    post = client.limit_posts[0]
    assert post["positionSide"] == ("LONG" if side == "BUY" else "SHORT")
    assert post["clientOrderId"] == guard_client_order_id(sig_m3.event_id)
    assert post["takeProfit"]["type"] == "TAKE_PROFIT_MARKET"
    assert post["stopLoss"]["type"] == "STOP_MARKET"
    limit_px = float(post["price"])
    assert (limit_px <= entry) if side == "BUY" else (limit_px >= entry)
    assert store.get_guard_order(sig_m3.event_id)["order_status"] == "PENDING_LIMIT"

    # Simulate FULL fill on BingX -> reconcile must place TP & SL immediately
    client.simulate_limit_fill(client.last_limit_oid, executed_qty=post["quantity"], avg_price=post["price"], status="FILLED")
    rec = guard.reconcile_order(sig_m3.event_id)
    assert rec["order_status"] == "FILLED"
    row = store.get_guard_order(sig_m3.event_id)
    assert row["protection_status"] == "CONFIRMED"
    assert float(row["protected_qty"]) == pytest.approx(float(post["quantity"]))
    assert client.order_posts == []
    assert store.executions[sig_m3.event_id]["sl_order_id"]
    assert store.executions[sig_m3.event_id]["tp_order_id"]


def test_m3_partial_fill_cancels_remainder_and_records_one_native_fill() -> None:
    _, reg, store, client, _, guard, _ = _make_guard_env()
    df = _make_m15_df(40, fomo_last_bar=True)
    sig = _sig_for(reg, "BTC-USDT", 101, close_ms=int(df["close_time"].iloc[-1]))
    thread = guard.submit(sig, candles_df=df)
    assert thread is not None
    thread.join(timeout=5)
    client.simulate_limit_fill(client.last_limit_oid, executed_qty="0.3",
                               avg_price=client.limit_posts[0]["price"], status="PARTIALLY_FILLED")
    result = guard.reconcile_order(sig.event_id)
    assert result["order_status"] == "CANCELLED"
    row = store.get_guard_order(sig.event_id)
    assert float(row["filled_qty"]) == pytest.approx(0.3)
    assert float(row["protected_qty"]) == pytest.approx(0.3)
    assert len(client.limit_posts) == 1
    assert client.order_posts == []
    assert set(store.executions) == {sig.event_id}
    ex = store.executions[sig.event_id]
    assert ex["sl_order_id"] and ex["tp_order_id"]
    assert ex["stage"] == "protected"


# ------------------------------------------------------------------
# 9 & 10. M3 TTL expiry and INV_A invalidation
# ------------------------------------------------------------------
def test_m3_ttl_expiry_and_inv_a_invalidation() -> None:
    # TTL expiry
    _, reg, store, client, _, guard, now_ref = _make_guard_env(execution_mode="live")
    df0 = _make_m15_df(40, fomo_last_bar=True, side="BUY")
    close_ms = int(df0["close_time"].iloc[-1])
    sig_m3 = _sig_for(reg, "BTC-USDT", 101, "BUY", close_ms=close_ms)
    t = guard.submit(sig_m3, candles_df=df0)
    t.join(timeout=5)
    exp_ms = int(store.get_guard_order(sig_m3.event_id)["expire_time_ms"])
    now_ref[0] = exp_ms + 1000
    guard.on_closed_candle("BTC-USDT", df0)
    assert store.get_guard_order(sig_m3.event_id)["order_status"] == "EXPIRED"

    # INV_A invalidation on M15 close below cluster low
    _, reg2, store2, client2, _, guard2, now2 = _make_guard_env(execution_mode="live")
    sig2 = _sig_for(reg2, "BTC-USDT", 101, "BUY", close_ms=close_ms)
    t2 = guard2.submit(sig2, candles_df=df0)
    t2.join(timeout=5)
    df_inv = _make_m15_df(40, fomo_last_bar=True, side="BUY", inv_a_cross=True)
    now2[0] = int(df_inv["close_time"].iloc[-1]) + 100
    guard2.on_closed_candle("BTC-USDT", df_inv)
    row2 = store2.get_guard_order(sig2.event_id)
    assert row2["order_status"] == "CANCELLED"
    assert row2["decision_reason"] == "LIMIT_INVALIDATED_M15_CLOSE"


# ------------------------------------------------------------------
# 11, 12, 13, 14. Duplicate signal, POST timeout, Restart recovery, Cancel/fill race
# ------------------------------------------------------------------
def test_m3_duplicate_timeout_recovery_and_cancel_fill_race() -> None:
    # Duplicate blocking for active strategy
    _, reg, store, client, _, guard, _ = _make_guard_env(execution_mode="live")
    df0 = _make_m15_df(40, fomo_last_bar=True, side="BUY")
    close_ms = int(df0["close_time"].iloc[-1])
    s1 = _sig_for(reg, "BTC-USDT", 101, "BUY", close_ms=close_ms)
    t1 = guard.submit(s1, candles_df=df0)
    t1.join(timeout=5)
    s2 = _sig_for(reg, "BTC-USDT", 101, "BUY", close_ms=close_ms + M15_MS)
    assert guard.submit(s2, candles_df=df0) is None
    assert len(client.limit_posts) == 1
    assert store.get_guard_order(s2.event_id)["decision_reason"] == "SKIPPED_BY_PENDING_ORDER"

    # POST timeout where exchange ACTUALLY received & filled order -> reconciles & protects without 2nd POST!
    _, reg2, store2, client2, _, guard2, _ = _make_guard_env(execution_mode="live")
    client2.limit_post_mode = "prefilled_timeout"
    s_to = _sig_for(reg2, "BTC-USDT", 101, "BUY", close_ms=close_ms)
    t_to = guard2.submit(s_to, candles_df=df0)
    t_to.join(timeout=5)
    assert len(client2.limit_posts) == 1
    row_to = store2.get_guard_order(s_to.event_id)
    assert row_to["order_status"] == "FILLED"
    assert row_to["protection_status"] == "CONFIRMED"

    # POST timeout where order never reached exchange AND GET temporarily errors -> RECONCILIATION_REQUIRED
    _, reg3, store3, client3, _, guard3, now3 = _make_guard_env(execution_mode="live")
    client3.limit_post_mode = "timeout"
    client3.get_mode = "error"
    s_unk = _sig_for(reg3, "BTC-USDT", 101, "BUY", close_ms=close_ms)
    t_unk = guard3.submit(s_unk, candles_df=df0)
    t_unk.join(timeout=5)
    assert store3.get_guard_order(s_unk.event_id)["order_status"] == "RECONCILIATION_REQUIRED"

    # Restart recovery when GET recovers -> NOT_FOUND -> transitions cleanly to CANCELLED
    client3.get_mode = "ok"
    rec_res = guard3.recover_pending(now_ms=now3[0])
    assert any(r["order_status"] == "CANCELLED" for r in rec_res)

    # Cancel vs Fill race: at TTL expiry, cancel_order raises 109421 because order filled simultaneously
    _, reg4, store4, client4, _, guard4, now4 = _make_guard_env(execution_mode="live")
    s_race = _sig_for(reg4, "BTC-USDT", 101, "BUY", close_ms=close_ms)
    t4 = guard4.submit(s_race, candles_df=df0)
    t4.join(timeout=5)
    oid4 = client4.last_limit_oid
    px4 = client4.limit_posts[0]["price"]
    qty4 = client4.limit_posts[0]["quantity"]
    client4.simulate_limit_fill(oid4, executed_qty=qty4, avg_price=px4, status="FILLED")
    # Now expire clock -> cancel_order raises 109421 because order status is FILLED, NOT NEW!
    now4[0] = int(store4.get_guard_order(s_race.event_id)["expire_time_ms"]) + 1000
    guard4.on_closed_candle("BTC-USDT", df0)
    row4 = store4.get_guard_order(s_race.event_id)
    assert row4["order_status"] == "FILLED"
    assert row4["protection_status"] == "CONFIRMED"


# ------------------------------------------------------------------
# 15. Protection failure does not halt subsequent independent signals + Rollback
# ------------------------------------------------------------------
def test_orphan_protection_no_halt_peer_isolation_and_safe_rollback() -> None:
    _, reg, store, client, _, guard, _ = _make_guard_env(execution_mode="live")
    df0 = _make_m15_df(40, fomo_last_bar=True, side="BUY")
    close_ms = int(df0["close_time"].iloc[-1])

    # BTC/101 fills while STOP_MARKET is rejected -> handle only this execution
    s_btc101 = _sig_for(reg, "BTC-USDT", 101, "BUY", close_ms=close_ms)
    t1 = guard.submit(s_btc101, candles_df=df0)
    t1.join(timeout=5)
    oid1 = client.last_limit_oid
    client.leg_mode["STOP_MARKET"] = "reject"
    client.simulate_limit_fill(oid1, executed_qty="0.5", avg_price=client.limit_posts[0]["price"], status="FILLED")
    guard.reconcile_order(s_btc101.event_id)
    assert store.get_guard_order(s_btc101.event_id)["protection_status"] == "FAILED"

    # Next independent signal for the same strategy is not blocked.
    client.leg_mode.clear()
    s_btc101_next = _sig_for(reg, "BTC-USDT", 101, "BUY", close_ms=close_ms + 2 * M15_MS)
    t_next = guard.submit(s_btc101_next, candles_df=df0)
    assert t_next is not None
    t_next.join(timeout=5)
    assert store.get_guard_order(s_btc101_next.event_id)["order_status"] == "PENDING_LIMIT"

    # Peer ETH-USDT/101 (same combo ID on ETH!) keeps trading cleanly once SL works
    client.leg_mode.clear()
    s_eth101 = _sig_for(reg, "ETH-USDT", 101, "BUY", close_ms=close_ms)
    t_eth = guard.submit(s_eth101, candles_df=df0)
    assert t_eth is not None
    t_eth.join(timeout=5)
    assert store.get_guard_order(s_eth101.event_id)["order_status"] == "PENDING_LIMIT"

    # Safe rollback cancels active pending limit & keeps any already-filled partial qty protected
    client.simulate_limit_fill(client.last_limit_oid, executed_qty="0.2", avg_price=client.limit_posts[-1]["price"], status="PARTIALLY_FILLED")
    rb = guard.cancel_pending_for_rollback(strategy_key="ETH-USDT/101")
    assert len(rb) == 1
    assert store.get_guard_order(s_eth101.event_id)["order_status"] == "CANCELLED"
    assert float(store.get_guard_order(s_eth101.event_id)["protected_qty"]) == pytest.approx(0.2)

    # Per-strategy M0 override routes signal cleanly as M0 passthrough
    _, reg_ov, store_ov, client_ov, _, guard_ov, _ = _make_guard_env(
        execution_mode="live", override='{"BTC-USDT/101": "M0"}'
    )
    assert guard_ov.effective_mode_for("BTC-USDT", 101) == "M0"
    s_ov = _sig_for(reg_ov, "BTC-USDT", 101, "BUY", close_ms=close_ms)
    t_ov = guard_ov.submit(s_ov, candles_df=df0)
    if t_ov is not None:
        t_ov.join(timeout=5)
    assert len(client_ov.entry_posts) == 1 and len(client_ov.limit_posts) == 0


@pytest.mark.parametrize("failure", ["claim_guard_order", "upsert_guard_order", "update_guard_order", "load_active_guard_orders"])
def test_limit_no_post_if_database_admission_fails(failure: str) -> None:
    _, reg, store, client, _, guard, _ = _make_guard_env()
    df = _make_m15_df(40, fomo_last_bar=True)
    sig = _sig_for(reg, "BTC-USDT", 101, close_ms=int(df["close_time"].iloc[-1]))
    store.fail.add(failure)
    thread = guard.submit(sig, candles_df=df)
    if thread:
        thread.join(timeout=5)
    assert client.limit_posts == []
    assert client.entry_posts == []


def test_market_continues_if_db_claim_fails() -> None:
    _, reg, store, client, executor, _, _ = _make_guard_env()
    store.fail.add("claim_execution")
    result = executor.execute(_sig_for(reg, "BTC-USDT", 104))
    assert result["stage"] == "protected"
    assert len(client.entry_posts) == 1


def test_limit_monitor_protects_between_candles_and_does_not_duplicate() -> None:
    import time
    _, reg, store, client, _, guard, _ = _make_guard_env()
    df = _make_m15_df(40, fomo_last_bar=True)
    sig = _sig_for(reg, "BTC-USDT", 101, close_ms=int(df["close_time"].iloc[-1]))
    thread = guard.submit(sig, candles_df=df)
    assert thread is not None
    thread.join(timeout=5)
    monitor = guard.limit_lifecycle
    monitor.start()
    try:
        client.simulate_limit_fill(client.last_limit_oid, executed_qty="0.2",
                                   avg_price=client.limit_posts[0]["price"], status="PARTIALLY_FILLED")
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if float(store.get_guard_order(sig.event_id).get("protected_qty", 0)) == 0.2:
                break
            time.sleep(0.01)
        assert float(store.get_guard_order(sig.event_id)["protected_qty"]) == 0.2
        guard.reconcile_order(sig.event_id)
        guard.reconcile_order(sig.event_id)
        assert len(client.order_posts) == 0
    finally:
        monitor.stop()


def test_cancel_unknown_remains_reconcilable() -> None:
    _, reg, store, client, _, guard, now = _make_guard_env()
    df = _make_m15_df(40, fomo_last_bar=True)
    sig = _sig_for(reg, "BTC-USDT", 101, close_ms=int(df["close_time"].iloc[-1]))
    thread = guard.submit(sig, candles_df=df)
    assert thread is not None
    thread.join(timeout=5)
    client.cancel_mode = "lost_not_applied"
    client.get_mode = "error"
    now[0] = int(store.get_guard_order(sig.event_id)["expire_time_ms"]) + 1000
    guard.on_closed_candle("BTC-USDT", df)
    assert store.get_guard_order(sig.event_id)["order_status"] == "RECONCILIATION_REQUIRED"
    assert len(store.load_active_guard_orders()) == 1


def test_native_limit_unknown_child_never_guesses_or_posts_duplicate_protection() -> None:
    _, reg, store, client, _, guard, _ = _make_guard_env()
    df = _make_m15_df(40, fomo_last_bar=True)
    sig = _sig_for(reg, "BTC-USDT", 101, close_ms=int(df["close_time"].iloc[-1]))
    t = guard.submit(sig, candles_df=df)
    assert t is not None
    t.join(timeout=5)
    client.simulate_limit_fill(client.last_limit_oid, executed_qty="0.5",
                               avg_price=client.limit_posts[0]["price"])
    parent = client.orders[client.last_limit_oid]
    del parent["stopLoss"]
    del parent["takeProfit"]
    result = guard.reconcile_order(sig.event_id)
    assert result["order_status"] == "RECONCILIATION_REQUIRED"
    assert not client.order_posts
    next_sig = _sig_for(reg, "BTC-USDT", 101, close_ms=sig.close_time + M15_MS)
    next_thread = guard.submit(next_sig, candles_df=df)
    assert next_thread is not None
    next_thread.join(timeout=5)
    assert len(client.limit_posts) == 2


def test_guard_defaults_live_and_legacy_resize_off(monkeypatch) -> None:
    monkeypatch.delenv("V3_EXECUTION_GUARD_MODE", raising=False)
    monkeypatch.delenv("V3_SL_RESIZE_MODE", raising=False)
    settings = V3Settings()
    assert settings.execution_guard_mode == "live"
    assert settings.sl_resize_mode == "off"
