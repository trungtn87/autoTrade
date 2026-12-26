"""Exact PRUNE parity against the original implementations from 9158af5."""
from __future__ import annotations

from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import pytest

from autotrade_v3 import l2_core as core
from autotrade_v3.live import l2_filters, l2_lab10 as lab
from autotrade_v3.live.strategy_registry import REGISTRY_LAB11_23, load_registry
from autotrade_v3.live.l2_lab10 import (
    C12V3Atr065NoExt24hFilter,
    C12_COMBO_ID,
    C14H3aKumoBandFilter,
    C15V5SellAtr140Filter,
    C6R2V4CombinedFilter,
    C6_COMBO_ID,
    C6_SYMBOL,
    C7R2V2AsymFilter,
    C7_COMBO_ID,
    FilterContext,
    M15_MS,
    OBConfig,
    Signal,
    SignalEvent,
    _custom_final14_signals,
    _custom_new6_raw_signals,
    _is_default_entry,
    _make_signal_event,
    approved,
    atr,
    build_c12_1h_features_lookup,
    build_c6_atr_ratio_lookup,
    build_c7_features_lookup,
    compute_eth_c1_l2_features,
    ensure_dt,
    entry_variants,
    generate_c6_cci_audit_sell_signals,
    precompute,
    resample_ohlcv,
    sma,
)


def cci(close_or_source: pd.Series, high: pd.Series, low: pd.Series, n: int) -> pd.Series:
    src = close_or_source; ma = sma(src, n)
    md = src.rolling(n, min_periods=n).apply(lambda a: np.mean(np.abs(a - np.mean(a))), raw=True)
    return (src - ma) / (0.015 * md.replace(0, np.nan))


def rma(s: pd.Series, n: int) -> pd.Series:
    x = s.astype(float).to_numpy()
    out = np.full(len(x), np.nan)
    if len(x) < n:
        return pd.Series(out, index=s.index)
    for i in range(n - 1, len(x)):
        w = x[i - n + 1:i + 1]
        if np.isfinite(w).all():
            out[i] = w.mean()
            start = i + 1
            break
    else:
        return pd.Series(out, index=s.index)
    for i in range(start, len(x)):
        if np.isfinite(x[i]) and np.isfinite(out[i - 1]):
            out[i] = (out[i - 1] * (n - 1) + x[i]) / n
    return pd.Series(out, index=s.index)


def _confirmed_pivots(d:pd.DataFrame,n:int):
    h=d.high.to_numpy(float); l=d.low.to_numpy(float); ph=np.full(len(d),np.nan); pl=np.full(len(d),np.nan)
    for j in range(n,len(d)-n):
        if h[j] > np.max(np.r_[h[j-n:j],h[j+1:j+n+1]]): ph[j+n]=h[j]
        if l[j] < np.min(np.r_[l[j-n:j],l[j+1:j+n+1]]): pl[j+n]=l[j]
    return ph,pl


def ob_context(df:pd.DataFrame,cfg:OBConfig=OBConfig())->pd.DataFrame:
    d=df.copy(); A=atr(d,14).to_numpy(float); ph,pl=_confirmed_pivots(d,cfg.pivot_len)
    o=d.open.to_numpy(float); h=d.high.to_numpy(float); l=d.low.to_numpy(float); c=d.close.to_numpy(float)
    n=len(d); buy=np.zeros(n,bool); sell=np.zeros(n,bool)
    bull_lo=np.full(n,np.nan); bull_hi=np.full(n,np.nan); bear_lo=np.full(n,np.nan); bear_hi=np.full(n,np.nan)
    sh=sl=np.nan; sh_broken=sl_broken=False; blo=bhi=np.nan; bro=-1; elo=ehi=np.nan; ero=-1
    for i in range(n):
        if np.isfinite(ph[i]): sh=ph[i]; sh_broken=False
        if np.isfinite(pl[i]): sl=pl[i]; sl_broken=False
        bull_bos=np.isfinite(sh) and not sh_broken and c[i]>sh
        bear_bos=np.isfinite(sl) and not sl_broken and c[i]<sl
        if bull_bos:
            sh_broken=True
            for j in range(1,min(cfg.search_bars,i)+1):
                k=i-j
                if c[k]<o[k]: blo,bhi,bro=l[k],h[k],k; break
        if bear_bos:
            sl_broken=True
            for j in range(1,min(cfg.search_bars,i)+1):
                k=i-j
                if c[k]>o[k]: elo,ehi,ero=l[k],h[k],k; break
        if np.isfinite(blo) and ((i-bro)>cfg.max_age or c[i]<blo): blo=bhi=np.nan; bro=-1
        if np.isfinite(ehi) and ((i-ero)>cfg.max_age or c[i]>ehi): elo=ehi=np.nan; ero=-1
        danger=(A[i]*cfg.danger_atr) if np.isfinite(A[i]) else 0.0
        buy[i]=np.isfinite(elo) and c[i]<=ehi and (elo-c[i])<=danger
        sell[i]=np.isfinite(bhi) and c[i]>=blo and (c[i]-bhi)<=danger
        bull_lo[i]=blo; bull_hi[i]=bhi; bear_lo[i]=elo; bear_hi[i]=ehi
    return pd.DataFrame({'buy_blocked':buy,'sell_blocked':sell,'bull_ob_low':bull_lo,'bull_ob_high':bull_hi,'bear_ob_low':bear_lo,'bear_ob_high':bear_hi},index=d.index)


def smc_direction(df: pd.DataFrame, swing_len: int = 50, confluence: bool = False) -> pd.Series:
    """Python port of Pine f_smc_dir() from SMC Same-Bar v11.
    Returns +1 strong bull, -1 strong bear, 0 mixed/neutral.
    """
    d=df.copy()
    h=d.high.to_numpy(float); l=d.low.to_numpy(float)
    o=d.open.to_numpy(float); c=d.close.to_numpy(float)
    n=len(d); out=np.zeros(n,dtype=np.int8)

    swing_leg=0; internal_leg=0
    swing_hi=np.nan; swing_lo=np.nan
    internal_hi=np.nan; internal_lo=np.nan
    swing_hi_crossed=False; swing_lo_crossed=False
    internal_hi_crossed=False; internal_lo_crossed=False
    swing_bias=0; internal_bias=0

    prev_swing_hi=np.nan; prev_swing_lo=np.nan
    prev_internal_hi=np.nan; prev_internal_lo=np.nan

    def crossover(i, level, prev_level):
        return i>0 and np.isfinite(level) and np.isfinite(prev_level) and c[i]>level and c[i-1]<=prev_level
    def crossunder(i, level, prev_level):
        return i>0 and np.isfinite(level) and np.isfinite(prev_level) and c[i]<level and c[i-1]>=prev_level

    for i in range(n):
        # Pine: high[L] > ta.highest(L), where highest covers current..L-1 bars.
        swing_new_high = i>=swing_len and h[i-swing_len] > np.max(h[i-swing_len+1:i+1])
        swing_new_low  = i>=swing_len and l[i-swing_len] < np.min(l[i-swing_len+1:i+1])
        old=swing_leg
        if swing_new_high: swing_leg=0
        elif swing_new_low: swing_leg=1
        swing_change=swing_leg-old

        ilen=5
        int_new_high = i>=ilen and h[i-ilen] > np.max(h[i-ilen+1:i+1])
        int_new_low  = i>=ilen and l[i-ilen] < np.min(l[i-ilen+1:i+1])
        oldi=internal_leg
        if int_new_high: internal_leg=0
        elif int_new_low: internal_leg=1
        int_change=internal_leg-oldi

        prev_swing_hi=swing_hi; prev_swing_lo=swing_lo
        prev_internal_hi=internal_hi; prev_internal_lo=internal_lo

        if swing_change==1:
            swing_lo=l[i-swing_len]; swing_lo_crossed=False
        elif swing_change==-1:
            swing_hi=h[i-swing_len]; swing_hi_crossed=False

        if int_change==1:
            internal_lo=l[i-ilen]; internal_lo_crossed=False
        elif int_change==-1:
            internal_hi=h[i-ilen]; internal_hi_crossed=False

        # ta.crossover uses previous value of the level series; if a level was just
        # initialized from na, crossover is false on that bar.
        bullbar=True; bearbar=True
        if confluence:
            upper=h[i]-max(c[i],o[i])
            # Pine expression preserved semantically as written.
            rhs=min(c[i], o[i]-l[i])
            bullbar=upper>rhs; bearbar=upper<rhs

        internal_bull_extra=(np.isfinite(internal_hi) and np.isfinite(swing_hi)
                             and internal_hi!=swing_hi and bullbar)
        if (not internal_hi_crossed and internal_bull_extra
            and crossover(i,internal_hi,prev_internal_hi)):
            internal_hi_crossed=True; internal_bias=1

        internal_bear_extra=(np.isfinite(internal_lo) and np.isfinite(swing_lo)
                             and internal_lo!=swing_lo and bearbar)
        if (not internal_lo_crossed and internal_bear_extra
            and crossunder(i,internal_lo,prev_internal_lo)):
            internal_lo_crossed=True; internal_bias=-1

        if (not swing_hi_crossed and crossover(i,swing_hi,prev_swing_hi)):
            swing_hi_crossed=True; swing_bias=1
        if (not swing_lo_crossed and crossunder(i,swing_lo,prev_swing_lo)):
            swing_lo_crossed=True; swing_bias=-1

        out[i]=1 if internal_bias==1 and swing_bias==1 else (-1 if internal_bias==-1 and swing_bias==-1 else 0)

    return pd.Series(out,index=d.index,name="smc_dir")


class _OriginalCore:
    def _generate_symbol(self, sym: str, d_in: pd.DataFrame, only_approved: bool=True, only_warmup_ready: bool=True) -> list[SignalEvent]:
        if not isinstance(d_in.index, pd.DatetimeIndex) or d_in.index.tz is None:
            raise ValueError('Need timestamp-indexed UTC M15 candles')
        d = d_in.tz_convert('UTC')
        t = d.index.asi8 // 1000000
        warmup_bars = self._spec.warmup_bars
        if len(d) < warmup_bars or d.index.has_duplicates or (not d.index.is_monotonic_increasing) or (t % M15_MS).any() or (t[1:] - t[:-1] != M15_MS).any():
            raise ValueError('M15 gapped, misaligned or insufficient live warmup')
        sym_combos = [c for c in self._spec.combos if c.symbol.upper() == sym.upper()]
        if not sym_combos:
            return []
        final14_combos = sorted([c for c in sym_combos if not c.is_new6], key=lambda c: c.combo_id)
        new6_combos = sorted([c for c in sym_combos if c.is_new6], key=lambda c: c.combo_id)
        wanted: dict[str, set[str]] = {}
        for c in final14_combos:
            wanted.setdefault(c.combo_name, set()).add(c.entry_variant)
        pc = precompute(d, wanted if wanted else None)
        selected = entry_variants(pc, wanted) if wanted else {}
        d1 = pc['d1']
        smc15 = smc_direction(d, 50, False)
        smc1 = smc_direction(d1, 50, False)
        obcfg = OBConfig(pivot_len=5, search_bars=12, max_age=80, danger_atr=0.5)
        ob15 = ob_context(d, obcfg)
        ob1 = ob_context(d1, obcfg)
        posmap = {ts: i for i, ts in enumerate(d.index)}
        events: list[SignalEvent] = []
        for c in final14_combos:
            native = c.native_timeframe
            if _is_default_entry(c):
                variants = [x for x in selected.get(c.combo_name, []) if x[0] == c.entry_variant]
                if len(variants) == 1:
                    _, L, S = variants[0]
                else:
                    L, S = _custom_final14_signals(pc, c)
            else:
                L, S = _custom_final14_signals(pc, c)
            rows = []
            for side_code, series in (('L', L), ('S', S)):
                for ot in series.index[series.fillna(False)]:
                    last = ot + (pd.Timedelta(minutes=45) if native == '1h' else pd.Timedelta(0))
                    if last not in posmap:
                        continue
                    sd = int((smc1 if native == '1h' else smc15).loc[ot])
                    ob = (ob1 if native == '1h' else ob15).loc[ot]
                    blocked = bool(ob['buy_blocked' if side_code == 'L' else 'sell_blocked'])
                    ok = bool(approved(side_code, sd, blocked, c.layer2))
                    rows.append((posmap[last], side_code, ot, sd, blocked, ok))
            rows.sort(key=lambda x: x[0])
            for p, side_code, ot, sd, blocked, ok in rows:
                ev = _make_signal_event(sym, c, side_code, ot, p, sd, blocked, ok, d, warmup_bars)
                if only_approved and (not ev.tags['approved']):
                    continue
                if only_warmup_ready and (not ev.tags['warmup_ready']):
                    continue
                events.append(ev)
        for c in new6_combos:
            L, S = _custom_new6_raw_signals(d1, c)
            for ot in d1.index:
                lng, shrt = (bool(L.loc[ot]), bool(S.loc[ot]))
                if lng == shrt:
                    continue
                last = ot + pd.Timedelta(minutes=45)
                if last not in posmap:
                    continue
                side_code = 'L' if lng else 'S'
                sd = int(smc1.loc[ot])
                blocked = bool(ob1.loc[ot, 'buy_blocked' if lng else 'sell_blocked'])
                ok = bool(approved(side_code, sd, blocked, c.layer2))
                ev = _make_signal_event(sym, c, side_code, ot, posmap[last], sd, blocked, ok, d, warmup_bars)
                if only_approved and (not ev.tags['approved']):
                    continue
                if only_warmup_ready and (not ev.tags['warmup_ready']):
                    continue
                events.append(ev)
        events.sort(key=lambda e: (e.signal_close_ms, int(e.tags['combo_id']), e.side))
        return events


class _OriginalEthC1H1Both1Strategy(lab.Lab10BaseStrategy):
    def generate_signals(self, data: dict[str, pd.DataFrame], symbols: list[str] | None=None, only_approved: bool=True, only_warmup_ready: bool=True) -> list[Signal]:
        """Generate signals across symbols, applying H1_BOTH_1 L2 exclusively to ETH-USDT/C1."""
        self.last_l2_rejections = []
        base_sigs = super().generate_signals(data=data, symbols=symbols, only_approved=only_approved, only_warmup_ready=only_warmup_ready)
        target_symbols = symbols or list(data.keys())
        if 'ETH-USDT' not in target_symbols or 'ETH-USDT' not in data:
            return base_sigs
        eth_features = compute_eth_c1_l2_features(data['ETH-USDT'])
        kept_non_c1 = [s for s in base_sigs if not (s.symbol == 'ETH-USDT' and s.combo_id == 1)]
        buys = self._generate_eth_c1_side(eth_features, side='BUY', only_approved=only_approved, only_warmup_ready=only_warmup_ready)
        sells = self._generate_eth_c1_side(eth_features, side='SELL', only_approved=only_approved, only_warmup_ready=only_warmup_ready)
        combined = kept_non_c1 + buys + sells
        combined.sort(key=lambda s: (s.signal_close_ms, s.combo_id, s.side))
        return combined


class _OriginalV3Lab8Strategy(lab.Lab10BaseStrategy):
    def generate_signals(self, data: dict[str, pd.DataFrame], symbols: Collection[str] | None=None, only_approved: bool=True, only_warmup_ready: bool=True) -> list[Signal]:
        """Generate all 30-combo V3_LAB_8 signals strictly from closed OHLCV bars."""
        sym_list = list(symbols) if symbols is not None else None
        base_sigs = super().generate_signals(data=data, symbols=sym_list, only_approved=only_approved, only_warmup_ready=only_warmup_ready)
        btc_m15 = data.get('BTC-USDT')
        eth_m15 = data.get('ETH-USDT')
        ctx = FilterContext()
        if btc_m15 is not None and (not btc_m15.empty):
            h3a_flt = C14H3aKumoBandFilter.from_1h_dataframe(resample_ohlcv(ensure_dt(btc_m15), '1h'))
            kept = [s for s in base_sigs if not (s.symbol == 'ETH-USDT' and int(s.combo_id) == 1) and h3a_flt.evaluate(s, ctx).action == 'KEEP']
        else:
            kept = [s for s in base_sigs if not (s.symbol == 'ETH-USDT' and int(s.combo_id) == 1)]
        kept = self._filter_eth_c10_asymmetric(kept, eth_m15)
        kept = self._filter_4h_sell_downtrend(kept, eth_m15, 'ETH-USDT', 102)
        kept = self._filter_batch_a_one_sided(kept)
        kept = self._filter_4h_sell_downtrend(kept, btc_m15, 'BTC-USDT', 103)
        kept = self._filter_4h_sell_downtrend(kept, eth_m15, 'ETH-USDT', 103)
        kept = self._filter_btc_c16_vortex_ratio(kept, btc_m15, min_ratio=1.22)
        kept = self._apply_eth_c14_atr_sl(kept, eth_m15)
        target_syms = set(symbols) if symbols is not None else set(data.keys())
        if 'BTC-USDT' in target_syms and btc_m15 is not None and (not btc_m15.empty):
            kept = [s for s in kept if not (s.symbol == 'BTC-USDT' and int(s.combo_id) == 1 and (s.side == 'BUY'))]
            kept.extend(self._regenerate_btc_c1_buy_vol_1_8(btc_m15, only_approved=only_approved, only_warmup_ready=only_warmup_ready))
        if 'ETH-USDT' in target_syms and eth_m15 is not None and (not eth_m15.empty):
            h1_sigs = self._h1_both_1.generate_signals(data=data, symbols=['ETH-USDT'], only_approved=only_approved, only_warmup_ready=only_warmup_ready)
            kept.extend((s for s in h1_sigs if s.symbol == 'ETH-USDT' and int(s.combo_id) == 1))
            eth_dt = ensure_dt(eth_m15)
            eth_15m = resample_ohlcv(eth_dt, '15min')
            eth_1h = resample_ohlcv(eth_dt, '1h')
            c15_flt = C15V5SellAtr140Filter.from_m15_dataframe(eth_m15)
            c12_ms, c12_atr, c12_ret = build_c12_1h_features_lookup(eth_1h)
            c12_flt = C12V3Atr065NoExt24hFilter(c12_ms, c12_atr, c12_ret)
            c15_ms, c7_vol, c7_1h_ms, c7_ema = build_c7_features_lookup(eth_15m, eth_1h)
            c7_flt = C7R2V2AsymFilter(c15_ms, c7_vol, c7_1h_ms, c7_ema)
            c6_ms, c6_atr_ratio = build_c6_atr_ratio_lookup(eth_1h)
            c6_flt = C6R2V4CombinedFilter(c6_ms, c6_atr_ratio)
            eth_filtered: list[Signal] = []
            for s in kept:
                if s.symbol == 'ETH-USDT':
                    cid = int(s.combo_id)
                    dec = None
                    if cid == 105:
                        dec = c15_flt.evaluate(s, ctx)
                    elif cid == C12_COMBO_ID:
                        ok, reason = c12_flt.evaluate_signal(s)
                        if not ok:
                            if only_approved:
                                continue
                            s = Signal(**{**s.__dict__, 'approved': False, 'rejection_reason': reason})
                    elif cid == C7_COMBO_ID:
                        dec = c7_flt.evaluate_signal(s)
                    elif cid == C6_COMBO_ID:
                        dec = c6_flt.evaluate_signal(s)
                    if dec is not None and dec.action != 'KEEP':
                        if only_approved:
                            continue
                        s = Signal(**{**s.__dict__, 'approved': False, 'rejection_reason': dec.reason})
                eth_filtered.append(s)
            kept = eth_filtered
            cfg_c6 = self.get_combo_config(C6_SYMBOL, C6_COMBO_ID)
            ep_c6 = self.get_exit_policy(C6_SYMBOL, C6_COMBO_ID)
            for s_sig in generate_c6_cci_audit_sell_signals(eth_dt, combo_name=str(cfg_c6.get('name', 'C6')), tp_pct=float(cfg_c6['tp_pct']), sl_pct=float(cfg_c6['sl_pct']), strategy_id=self.strategy_id, exit_policy=ep_c6, exit_policy_hash=ep_c6.get_policy_hash(), warmup_end_ms=None):
                dec = c6_flt.evaluate_signal(s_sig)
                if dec.action != 'KEEP':
                    if only_approved:
                        continue
                    s_sig = Signal(**{**s_sig.__dict__, 'approved': False, 'rejection_reason': dec.reason})
                kept.append(s_sig)
        kept.sort(key=lambda s: (int(s.signal_close_ms), s.symbol, int(s.combo_id), s.side))
        return kept


def _walk(n, seed):
    rng = np.random.default_rng(seed)
    close = 3000 * np.exp(np.cumsum(rng.normal(0, .004, n)))
    start = np.r_[close[0], close[:-1]]
    return pd.DataFrame({
        "open": start,
        "high": np.maximum(start, close) + rng.uniform(0, 7, n),
        "low": np.minimum(start, close) - rng.uniform(0, 7, n),
        "close": close,
        "volume": rng.lognormal(5, 1.3, n),
    }, index=pd.date_range("2024-01-01", periods=n, freq="15min", tz="UTC").as_unit("ns"))


def _assert_identical(actual, expected):
    if isinstance(expected, pd.DataFrame):
        pd.testing.assert_frame_equal(actual, expected, check_exact=True)
        for col in expected:
            _assert_identical(actual[col], expected[col])
        return
    if isinstance(expected, pd.Series):
        pd.testing.assert_series_equal(actual, expected, check_exact=True)
        actual, expected = actual.to_numpy(), expected.to_numpy()
    np.testing.assert_array_equal(actual, expected, strict=True)
    # Include signed zero and the exact NaN representation in the comparison.
    assert actual.tobytes() == expected.tobytes()


@pytest.mark.parametrize("case", ["walk", "flat", "ties", "nan", "short", "zero_volume", "nonfinite"])
def test_indicator_parity(case, monkeypatch):
    d = _walk(3 if case == "short" else 513, 7)
    if case == "flat":
        d.loc[:, ["open", "high", "low", "close"]] = 100.0
    elif case == "ties":
        d.loc[d.index[30:34], "high"] = 5000.0
        d.loc[d.index[80:84], "low"] = 10.0
    elif case == "nan":
        d.iloc[[0, 1, 101, 205]] = np.nan
    elif case == "zero_volume":
        d["volume"] = 0.0
    elif case == "nonfinite":
        d.loc[d.index[90], "close"] = np.inf
        d.loc[d.index[310], "close"] = -np.inf
    before = d.copy(deep=True)
    for n in (1, 14, 21):
        _assert_identical(core.rma(d.close, n), rma(d.close, n))
    for n in (9, 10):
        for src in (d.close, d.close.iloc[::-1]):
            _assert_identical(core.cci(src, d.high, d.low, n), cci(src, d.high, d.low, n))
    for n in (1, 5, 50):
        for actual, expected in zip(core._confirmed_pivots(d, n), _confirmed_pivots(d, n)):
            _assert_identical(actual, expected)
        for confluence in (False, True):
            _assert_identical(core.smc_direction(d, n, confluence), smc_direction(d, n, confluence))
    for cfg in (OBConfig(), OBConfig(danger_atr=0.5)):
        actual = core.ob_context(d, cfg)
        with monkeypatch.context() as patch:
            patch.setattr(core, "rma", rma)
            _assert_identical(actual, ob_context(d, cfg))
    _assert_identical(d, before)


# Place the verbatim methods immediately before Lab10BaseStrategy in the
# reference MRO so their zero-argument super() calls reach the original base.
class _ReferenceLab10(lab.V3Lab10Strategy, _OriginalV3Lab8Strategy):
    pass


class _ReferenceH1(lab.EthC1H1Both1Strategy, _OriginalEthC1H1Both1Strategy):
    pass


def _original_strategy(patch):
    for name in ("rma", "cci", "_confirmed_pivots", "ob_context", "smc_direction"):
        patch.setattr(core, name, globals()[name])
        if hasattr(lab, name):
            patch.setattr(lab, name, globals()[name])
    patch.setattr(l2_filters, "cci", cci)
    patch.setattr(lab.Lab10CoreStrategy, "_generate_symbol", _OriginalCore._generate_symbol)
    patch.delattr(lab.V3Lab8Strategy, "generate_signals")
    patch.delattr(lab.EthC1H1Both1Strategy, "generate_signals")
    patch.setattr(lab, "EthC1H1Both1Strategy", _ReferenceH1)
    return _ReferenceLab10()


def _signals(strategy, symbol, frame, **kwargs):
    allowed = {(symbol, c.combo_id) for c in load_registry(REGISTRY_LAB11_23).for_symbol(symbol)}
    return strategy.generate_signals_for_combos({symbol: frame}, symbols=[symbol], allowed_combos=allowed, **kwargs)


def _assert_signals(actual, expected):
    assert actual == expected  # full dataclasses, including nested exit policies, in order
    for got, want in zip(actual, expected):
        for left, right in ((got, want), (got.exit_policy, want.exit_policy)):
            for key, value in vars(right).items():
                other = getattr(left, key)
                assert type(other) is type(value)
                if isinstance(value, float):
                    assert other.hex() == value.hex()


def test_full_prune_lists_and_two_threads(monkeypatch):
    frames = {"BTC-USDT": _walk(3400, 14), "ETH-USDT": _walk(12000, 99)}
    before = {sym: d.copy(deep=True) for sym, d in frames.items()}
    with monkeypatch.context() as patch:
        original = _original_strategy(patch)
        expected = {sym: _signals(original, sym, d) for sym, d in frames.items()}
        rejections = original._h1_both_1.last_l2_rejections
    assert all(expected.values())
    assert any(s.combo_id == 1 for s in expected["ETH-USDT"])
    strategy = lab.V3Lab10Strategy()
    serial = {sym: _signals(strategy, sym, d) for sym, d in frames.items()}
    for sym in frames:
        _assert_signals(serial[sym], expected[sym])
    assert strategy._h1_both_1.last_l2_rejections == rejections
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {sym: pool.submit(_signals, strategy, sym, d) for sym, d in frames.items()}
        for sym, future in futures.items():
            _assert_signals(future.result(), serial[sym])
    for sym, d in frames.items():
        _assert_identical(d, before[sym])


def test_eth_history_with_gaps_in_values_and_zero_volume(monkeypatch):
    d = _walk(3400, 7)
    d.iloc[[0, 2500], :4] = np.nan
    d.iloc[50:70, :4] = 3000.0
    d["volume"] = 0.0
    before = d.copy(deep=True)
    with monkeypatch.context() as patch:
        original = _original_strategy(patch)
        expected = _signals(original, "ETH-USDT", d, only_warmup_ready=False)
        with pytest.raises(ValueError, match="insufficient live warmup"):
            _signals(original, "ETH-USDT", d.iloc[:-1])
    assert expected
    strategy = lab.V3Lab10Strategy()
    _assert_signals(_signals(strategy, "ETH-USDT", d, only_warmup_ready=False), expected)
    with pytest.raises(ValueError, match="insufficient live warmup"):
        _signals(strategy, "ETH-USDT", d.iloc[:-1])
    _assert_identical(d, before)


def test_unfiltered_history_and_warmup_boundary(monkeypatch):
    # Check all raw events, including rejected events and the pre-warmup history.
    d = _walk(3400, 14)
    core_strategy = lab.V3Lab10Strategy()._core._inner
    with monkeypatch.context() as patch:
        _original_strategy(patch)
        events = core_strategy._generate_symbol("BTC-USDT", d, False, False)
    assert any(not e.tags["approved"] for e in events)
    assert any(e.tags["warmup_ready"] for e in events)
    for approved_only in (False, True):
        for ready_only in (False, True):
            expected = [e for e in events if (not approved_only or e.tags["approved"])
                        and (not ready_only or e.tags["warmup_ready"])]
            assert core_strategy._generate_symbol("BTC-USDT", d, approved_only, ready_only) == expected
