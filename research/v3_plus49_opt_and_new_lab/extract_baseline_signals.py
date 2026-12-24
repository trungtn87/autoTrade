"""Extract and cache raw closed-M15 baseline signals for all 49 PLUS49 strategies."""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

REPO_ROOT = Path(r"D:\AutoTrade_dashboard_monthly")
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from autotrade_v3.live.l2_lab10 import V3Lab10Strategy
from autotrade_v3.live.l2_tv21 import TV21_CONFIGS_V2_1, generate_tv21_signals_from_m15
from autotrade_v3.strategy.plus49.runtime import generate_plus49_ict_signals
from research.v3_plus49_opt_and_new_lab.backtest_harness import (
    CACHE_DIR,
    OFFICIAL_DIR,
    load_m15_frames,
)


def main() -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    reg = pd.read_csv(OFFICIAL_DIR / "REGISTRY_49.csv")
    m15 = load_m15_frames()
    print(f"Loaded M15: BTC={len(m15['BTC-USDT']):,}, ETH={len(m15['ETH-USDT']):,}")

    rows: list[dict] = []

    # 1. PRUNE23 via V3Lab10Strategy
    p23 = reg.loc[reg["source_group"].eq("PRUNE23")]
    allowed_p23 = {(str(r.symbol), int(r.combo_id)) for r in p23.itertuples()}
    strat = V3Lab10Strategy()
    for sym in ("BTC-USDT", "ETH-USDT"):
        sym_combos = {(s, c) for (s, c) in allowed_p23 if s == sym}
        sigs = strat.generate_signals_for_combos(
            {sym: m15[sym]},
            allowed_combos=sym_combos,
            symbols=[sym],
            only_approved=True,
            only_warmup_ready=True,
        )
        print(f"[PRUNE23] {sym}: {len(sigs)} raw signals")
        for s in sigs:
            skey = f"{s.symbol}/{int(s.combo_id)}"
            r_match = p23.loc[p23["strategy_key"].eq(skey)].iloc[0]
            rows.append({
                "strategy_key": skey,
                "symbol": s.symbol,
                "combo_id": int(s.combo_id),
                "combo_name": str(r_match["combo_name"]),
                "display_id": str(r_match["display_id"]),
                "source_group": "PRUNE23",
                "timeframe": str(r_match["timeframe"]),
                "guard_mode": str(r_match["guard_mode"]),
                "side": str(s.side).upper(),
                "signal_close_ms": int(s.signal_close_ms),
                "ref_entry_price": float(s.entry_price),
                "tp_pct": float(s.tp_pct),
                "sl_pct": float(s.sl_pct),
            })

    # 2. TV20 via TV21_CONFIGS_V2_1 (full 3y M15 frame)
    tv_reg = reg.loc[reg["source_group"].eq("TV20")]
    tv_map = {str(r.display_id): r for r in tv_reg.itertuples()}
    for cfg in TV21_CONFIGS_V2_1:
        if cfg.display_id not in tv_map:
            continue
        r_match = tv_map[cfg.display_id]
        # Pass full M15 length as window_bars so complete 3y history is evaluated causally
        full_cfg = type(cfg)(
            display_id=cfg.display_id,
            combo_id=cfg.combo_id,
            symbol=cfg.symbol,
            timeframe=cfg.timeframe,
            strategy_id=cfg.strategy_id,
            internal_variant=cfg.internal_variant,
            wrapper_variant=cfg.wrapper_variant,
            tp_pct=cfg.tp_pct,
            sl_pct=cfg.sl_pct,
            warmup_bars=cfg.warmup_bars,
            window_bars=len(m15[cfg.symbol]),
        )
        sigs = generate_tv21_signals_from_m15(m15[cfg.symbol], full_cfg, only_latest_closed=False)
        print(f"[TV20] {cfg.display_id} ({cfg.symbol} {cfg.timeframe}): {len(sigs)} raw signals")
        for s in sigs:
            skey = f"{s.symbol}/{int(s.combo)}"
            rows.append({
                "strategy_key": skey,
                "symbol": s.symbol,
                "combo_id": int(s.combo),
                "combo_name": str(r_match.combo_name),
                "display_id": str(r_match.display_id),
                "source_group": "TV20",
                "timeframe": str(r_match.timeframe),
                "guard_mode": str(r_match.guard_mode),
                "side": str(s.side).upper(),
                "signal_close_ms": int(s.close_time),
                "ref_entry_price": float(s.entry),
                "tp_pct": float(s.tp_pct),
                "sl_pct": float(s.sl_pct),
            })

    # 3. ICT6 via generate_plus49_ict_signals
    ict_reg = reg.loc[reg["source_group"].eq("ICT6")]
    ict_map = {str(r.strategy_key): r for r in ict_reg.itertuples()}
    ict_sigs = generate_plus49_ict_signals(m15, only_latest_closed=False, rolling_window_bars=None)
    print(f"[ICT6] total: {len(ict_sigs)} raw signals")
    for s in ict_sigs:
        skey = f"{s.symbol}/{int(s.combo_id)}"
        r_match = ict_map[skey]
        rows.append({
            "strategy_key": skey,
            "symbol": s.symbol,
            "combo_id": int(s.combo_id),
            "combo_name": str(r_match.combo_name),
            "display_id": str(r_match.display_id),
            "source_group": "ICT6",
            "timeframe": str(r_match.timeframe),
            "guard_mode": str(r_match.guard_mode),
            "side": str(s.side).upper(),
            "signal_close_ms": int(s.signal_close_ms),
            "ref_entry_price": float(s.entry_price),
            "tp_pct": float(s.tp_pct),
            "sl_pct": float(s.sl_pct),
        })

    out_df = pd.DataFrame(rows).sort_values(["signal_close_ms", "strategy_key", "side"]).reset_index(drop=True)
    # Deduplicate exact identity defensively
    before = len(out_df)
    out_df = out_df.drop_duplicates(subset=["strategy_key", "side", "signal_close_ms"], keep="first").reset_index(drop=True)
    print(f"Saved {len(out_df)} signals (deduped from {before}) across {out_df['strategy_key'].nunique()} strategies")
    print(out_df.groupby("source_group").size().to_dict())
    out_df.to_parquet(CACHE_DIR / "baseline_signals_49.parquet", index=False)


if __name__ == "__main__":
    main()
