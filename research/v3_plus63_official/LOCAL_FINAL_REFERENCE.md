# Tham chiếu cuối cùng Local: `PLUS63_OPT_V1` (`P3_PLUS63_OPT_V1`)

- **Trạng thái**: **`FINAL_LOCAL_OFFICIAL_BENCHMARK`** — bản cuối chính thức của môi trường nghiên cứu local, dùng làm mốc tham chiếu cho mọi nâng cấp/PR sau này.
- **Ngày Owner chốt**: `2026-12-24`
- **Thay thế**: `PLUS61_OPT_V1` (`research/v3_plus61_official/`, vẫn giữ nguyên không chỉnh sửa để đối chiếu lịch sử).
- **Ranh giới live**: **Không** sửa `main`, `autotrade_v2/`, `autotrade_v3/live/`, production DB hay gọi sàn. Mọi thay đổi lên live phải đi qua PR riêng theo `docs/governance/AI_ROLES_WORKFLOW.md` và được Owner duyệt rõ ràng.

---

## 1. Cấu trúc danh mục (63 chiến lược)

- **Theo symbol**: `BTC-USDT`: **27** (42.9%) · `ETH-USDT`: **36** (57.1%)
- **Theo nhóm (`source_group`)**:
  - `PRUNE23`: **23** (12 BTC / 11 ETH)
  - `TV20`: **20** (8 BTC / 12 ETH) — `TV04` (`BTC-USDT/31004`) khóa tại baseline `M3`
  - `ICT6`: **6** (1 BTC / 5 ETH)
  - `NEW_INTRADAY`: **4** (2 BTC / 2 ETH)
  - `NEW_SWING`: **8** (3 BTC / 5 ETH)
  - `NEW_ORTHO`: **2** (1 BTC / 1 ETH — bổ sung mới từ `research/v3_plus61_orthogonal_lab/`)
- **Theo guard (`guard_mode`)**: `M0`: **36** · `M1`: **5** · `M2`: **10** · `M3`: **12**
- **Chuẩn mô phỏng**: `DIRECT_CLOSED_M15`, HTF resample `STRICT_CAUSAL_COMPLETE_UTC_BUCKETS_FROM_M15`, thực thi `M1_LOCAL_BACKTEST_ONLY`, `ALL_SIGNALS_PORTFOLIO`, vốn `\$1,000`, notional `\$100/lệnh`, đòn bẩy BTC `100x` / ETH `50x`, `ambiguity_policy=CONSERVATIVE`, funding lịch sử 8h có dấu (`[2023-11-01, 2026-11-01)` UTC).

---

## 2. Kết quả danh mục chuẩn (`PLUS49_GUARD17` → `PLUS61_OPT_V1` → `PLUS63_OPT_V1`)

| Profile | Danh mục | #CL | Trades | Full Net (`$`) | PF | `M2M DD` (`$`) | **`Net / M2M`** | `DEV Net` | `VAL Net` | `HOLD Net` (`PF`, `M2M`) |
| --- | --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `IDEAL` | `PLUS49_GUARD17` | 49 | 7,413 | `2,383.97` | 1.474 | `165.08` | 14.44 | `1,703.33` | `357.65` | `322.98` (`1.37`, `156.85`) |
| `IDEAL` | `PLUS61_OPT_V1` | 61 | 8,646 | `4,014.31` | 1.598 | `206.18` | 19.47 | `2,902.33` | `703.26` | `408.72` (`1.36`, `206.18`) |
| `IDEAL` | **`PLUS63_OPT_V1`** | **63** | **8,842** | **`4,145.85`** | 1.591 | **`202.48`** | **`20.48`** | `2,980.69` | `759.45` | `405.71` (`1.34`, **`202.48`**) |
| `BASE` | `PLUS49_GUARD17` | 49 | 7,413 | `2,131.00` | 1.413 | `177.01` | 12.04 | `1,541.58` | `313.66` | `275.76` (`1.31`, `161.23`) |
| `BASE` | `PLUS61_OPT_V1` | 61 | 8,646 | `3,688.01` | 1.537 | `215.15` | 17.14 | `2,705.89` | `637.51` | `344.61` (`1.29`, `215.15`) |
| `BASE` | **`PLUS63_OPT_V1`** | **63** | **8,842** | **`3,815.60`** | 1.532 | `218.06` | **`17.50`** | `2,781.63` | `693.05` | `340.92` (`1.28`, **`212.64`**) |
| `STRESS` | `PLUS49_GUARD17` | 49 | 7,413 | `1,630.71` | 1.303 | `202.19` | 8.07 | `1,225.52` | `222.79` | `182.40` (`1.19`, `176.37`) |
| `STRESS` | `PLUS61_OPT_V1` | 61 | 8,646 | `3,201.42` | 1.451 | `240.71` | 13.30 | `2,390.87` | `569.22` | `241.34` (`1.20`, `240.71`) |
| `STRESS` | **`PLUS63_OPT_V1`** | **63** | **8,842** | **`3,323.16`** | 1.449 | **`238.54`** | **`13.93`** | `2,462.77` | `623.74` | `236.64` (`1.19`, **`238.54`**) |

---

## 3. Đặc tả 2 chiến lược mới (`NEW_ORTHO`) bổ sung trên `PLUS61_OPT_V1`

Code nguồn: `research/v3_plus61_orthogonal_lab/orthogonal_strategies.py` (cả 2 đều **PASS `verify_causality_multi`** trên 3 mốc cắt thời gian `2024-06-15`, `2025-03-01`, `2026-01-15` UTC). Tối ưu thoát lệnh (`opt_new2_exit.py`, 139 cấu hình/chiến lược trên `m15_dv < 2026-05-01 UTC`): **0 cấu hình vượt cổng an toàn → giữ nguyên `M0` fixed RR gốc**.

| `combo_id` | `strategy_key` | Họ / Cơ chế | TF / Guard / Exit | Tham số khóa | `Corr vs PLUS61` | `STRESS` (`n`, Net, PF, `M2M`, `DEV`/`VAL`/`HOLD`) | `BASE` / `IDEAL` Full Net |
| :---: | --- | --- | :---: | --- | :---: | --- | :---: |
| **`63001`** | `ETH-USDT/O2_ETH_H4_44` | `O2_CROSS_LEADLAG` (`fakeout_fade` ETH↔BTC) | `H4` / `M0` / `ORTHO_FIXED_RR` | `imp_th=1.2, wick_min=0.3, rr=1.8, sl_atr_mult=1.5, cooldown_bars=4, sl=[0.008,0.035]` | **`+0.0022`** | `70`, **`+$55.73`**, `1.52`, `$22.79`, `+40.43 / +13.23 / +2.07` | `+$57.84` / `+$59.26` |
| **`63002`** | `BTC-USDT/O8_BTC_H6_176` | `O8_DONCHIAN_CLV_DIV` (`rsi14` divergence) | `H6` / `M0` / `ORTHO_FIXED_RR` | `lookback=20, osc=rsi14, margin=3.0, rr=2.0, sl_atr_mult=1.5, cooldown_bars=4, sl=[0.008,0.035]` | **`-0.0208`** | `126`, **`+$66.01`**, `1.34`, `$25.66`, `+31.48 / +41.30 / -6.76` | `+$69.75` / `+$72.28` |

---

## 4. Bản đồ tệp tham chiếu & lưu ý minh bạch

- **Con trỏ benchmark active**: `research/ACTIVE_LOCAL_BENCHMARK.json`
- **Ngữ nghĩa 63 combo (19 cột chuẩn, không làm tròn)**: `research/v3_plus63_official/plus63_combo_semantics.csv`
- **Registry đầy đủ**: `research/v3_plus63_official/REGISTRY_63.csv`
- **Cấu hình đóng băng + tham số nhúng**: `research/v3_plus63_official/FROZEN_CONFIG.json`
- **Ledger & bảng chuẩn**: `TRADE_LEDGER_PLUS63.parquet`, `COMPARISON_LEDGERS.parquet`, `PORTFOLIO_SUMMARY.csv`, `COMPARISON_PORTFOLIOS.csv`, `PER_STRATEGY.csv`, `MONTHLY_SUMMARY.csv`, `YEARLY_STRATEGY.csv`, `CUMULATIVE_PNL.csv`, `BACKTEST_REFERENCE.json`, `historical_PLUS61_REFERENCE.json`, `RUN_MANIFEST.json`.
- **Dashboard offline**: `research/v3_plus63_official/dashboard/index.html` (`open_dashboard.bat`).
- **Lưu ý minh bạch (`selection_transparency_note`)**: Owner chọn 2/4 chiến lược trực giao (`O2_ETH_H4_44` và `O8_BTC_H6_176`, đều dương 4/4 năm) sau khi xem kết quả `HOLD` của vòng nghiên cứu `O1`–`O8`. Khi đánh giá live/PR tiếp theo, cần theo dõi riêng hiệu năng **forward từ `2026-11-01` trở đi** để kiểm chứng OOS thật sự.
- **Lưu ý đối chiếu khi port sang live**: 61 chiến lược cũ có `FIXED_TP_SL_OPT` (gồm BE 1 bước trên 12/43 combo PRUNE23+TV20, `max_bars_held` trên 4/43 combo, filter `NO_H4_ATR_Q90` trên `ETH-USDT/7`, `be_trigger_r=1.0` trên `ETH-USDT/49006`) — đối chiếu từng cột trong `plus63_combo_semantics.csv` trước mỗi PR live.
