# Báo Cáo Tổng Hợp: Xây Dựng & Thẩm Định Chiến Lược Swing Mới (N5–N8)

> **Tuân thủ Anti-Overfit & HOLD Protection:** Toàn bộ thiết kế, sàng lọc, nâng cấp guard (`M0`–`M3`), kiểm tra độc lập, nhân quả và độ nhạy ±15% TP/SL chỉ sử dụng dữ liệu **`DEV` (`[2023-11-01, 2025-11-01)`)** và **`VAL` (`[2025-11-01, 2026-05-01)`)**. Dữ liệu **`HOLD` (`>= 2026-05-01 UTC`)** được cắt bỏ hoàn toàn trước khi sinh tín hiệu và loại trừ bằng `end_ms_exclusive=HOLD_START_MS`. Tất cả chiến lược chỉ dùng **nến M15 đã đóng** được resample nhân quả sang `H2`/`H4`/`H6`/`H8`.

## 1. Tổng Quan Kết Quả Sàng Lọc

| Họ chiến lược | Mô tả ngắn | Timeframe khảo sát | Số cấu hình sàng lọc (Stage 1/1b) | Đạt `ok_pf` (DEV/VAL) | Đạt `stage1_pass` | Số chiến lược vào vòng chốt |
|---|---|---|---:|---:|---:|---:|
| **N5** | Pure Price-Action Range Contraction Breakout (`NR7` / Inside Bar) | `H4`, `H6`, `H8` | 87 | 15 | 8 | **2** (`BTC_N5_H6`, `ETH_N5_H6`) |
| **N6** | Choppiness / Efficiency-Ratio Adaptive Band Mean-Reversion | `H2`, `H4`, `H6` | 142 | 5 | 2 | **2** (`ETH_N6_H2`, `ETH_N6_H6`) |
| **N7** | Impulse Bar + Shallow Lower-Volume Flag Continuation | `H2`, `H4`, `H6` | 146 | 34 | 13 | **3** (`BTC_N7_H6`, `ETH_N7_H2`, `ETH_N7_H4`) |
| **N8** | `H6` Volatility-Normalized Range Breakout + Breakeven Protection | `H6` | 252 + 720 | 3 + 24 | 0 + 13 | **1** (`BTC_N8_H6`) |
| **Tổng** | **4 họ độc lập, không trùng Supertrend/Hull/Ichimoku/Donchian/SSL/STC/ICT** | `H2`, `H4`, `H6`, `H8` | **1.347** | **81** | **36** | **8** |

- Vòng thẩm định nghiêm ngặt (`validate_and_select_swing.py`) đánh giá **71 dòng kiểm thử** (20 cấu hình shortlist × guard `M0`/`M1`/`M2`/`M3`).
- Cả **8/8 bucket** đều vượt **toàn bộ cổng kiểm định bắt buộc** và **0 bị loại khi deduplicate** (tương quan cặp cao nhất chỉ `+0.291`, overlap cặp cao nhất chỉ `0.208`).

## 2. Danh Sách 8 Chiến Lược Swing Đã Đóng Băng (DEV+VAL STRESS, $100 Notional)

| Display ID | Strategy Key | Họ | Sym / TF | Guard | BE Ratio | Trades (D/V) | DEV Net (PF) | VAL Net (PF) | DV Net STRESS | DV Net BASE | M2M DD (1m) | Net/M2M | BUY / SELL | Corr Port | Max Corr | Max Overlap | Causality | ±15% Sens |
|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|
| `BTC_N5_H6` | `BTC-USDT/N5_H6_M3` | N5 | BTC `H6` | `M3` | — | 69 (60/9) | +49.99 (1.55) | +3.18 (1.20) | **+53.18** | +55.25 | 18.87 | 2.82 | +39.85 / +13.33 | +0.173 | 0.158 | 0.113 | PASS | PASS |
| `ETH_N5_H6` | `ETH-USDT/N5_H6_M2` | N5 | ETH `H6` | `M2` | — | 67 (56/11) | +57.24 (1.61) | +16.24 (1.93) | **+73.47** | +75.47 | 19.89 | 3.69 | +19.67 / +53.80 | +0.184 | 0.171 | 0.115 | PASS | PASS |
| `ETH_N6_H2` | `ETH-USDT/N6_H2_M0` | N6 | ETH `H2` | `M0` | — | 66 (50/16) | +15.00 (1.26) | +18.33 (2.20) | **+33.33** | +40.94 | 14.08 | 2.37 | +31.56 / +1.76 | **-0.038** | **0.065** | **0.049** | PASS | PASS |
| `ETH_N6_H6` | `ETH-USDT/N6_H6_M0` | N6 | ETH `H6` | `M0` | — | 148 (120/28) | +62.42 (1.29) | +6.42 (1.12) | **+68.84** | +73.32 | 20.38 | 3.38 | +95.71 / -26.87 | **-0.002** | 0.114 | 0.076 | PASS | PASS |
| `BTC_N7_H6` | `BTC-USDT/N7_H6_M1` | N7 | BTC `H6` | `M1` | — | 49 (36/13) | +31.40 (1.54) | +31.90 (2.80) | **+63.30** | +64.76 | 23.18 | 2.73 | +17.84 / +45.47 | +0.138 | 0.179 | 0.138 | PASS | PASS |
| `ETH_N7_H2` | `ETH-USDT/N7_H2_M2` | N7 | ETH `H2` | `M2` | — | 69 (58/11) | +37.10 (1.49) | +10.16 (1.85) | **+47.26** | +49.33 | 21.13 | 2.24 | +16.55 / +30.71 | +0.221 | 0.247 | 0.117 | PASS | PASS |
| `ETH_N7_H4` | `ETH-USDT/N7_H4_M2` | N7 | ETH `H4` | `M2` | — | 64 (46/18) | +89.53 (2.31) | +30.09 (2.02) | **+119.62** | +121.49 | 24.72 | **4.84** | +47.38 / +72.24 | +0.260 | 0.238 | 0.128 | PASS | PASS |
| `BTC_N8_H6` | `BTC-USDT/N8_H6_M2` | N8 | BTC `H6` | `M2` | 0.65 | 135 (108/27) | +59.32 (1.46) | +13.09 (1.37) | **+72.41** | +76.47 | 22.53 | 3.21 | +58.61 / +13.80 | +0.304 | 0.338 | 0.261 | PASS | PASS |

### Tổng hợp danh mục 8 chiến lược mới (cộng gộp cơ học DEV+VAL STRESS)
- **Tổng số lệnh DEV+VAL:** 667 lệnh (49 lệnh trên `BTC_N7_H6` đến 148 lệnh trên `ETH_N6_H6`).
- **Tổng lợi nhuận ròng DEV+VAL STRESS:** **+$531.41** (trên $100 notional mỗi chiến lược).
- **Khung thời gian hoàn toàn mới chưa có trong PLUS49:** `H6` (5/8 chiến lược) và `H2` (2/8 chiến lược).
- **Tính bổ trợ cực cao:** `ETH_N6_H2` và `ETH_N6_H6` có tương quan **âm** với danh mục `P3_PLUS49_GUARD17` (`-0.038` và `-0.002`), đồng thời tương quan âm nhẹ với chính các chiến lược breakout/continuation `N5`/`N7`/`N8` (`-0.02` đến `-0.12`).

## 3. Phân Tích Nâng Cấp Guard (`M0` → `M1`/`M2`/`M3`)
Chỉ nâng cấp khi DEV+VAL STRESS cải thiện mà số lệnh không giảm quá 10%:
- `BTC_N5_H6`: `M0` (+49.33, 70 lệnh, M2M 20.57) → **`M3`** (**+53.18**, 69 lệnh, giảm 1.4%, M2M 18.87).
- `ETH_N5_H6`: `M0` (+63.74, 70 lệnh, M2M 19.57) → **`M2`** (**+73.47**, 67 lệnh, giảm 4.3%, M2M 19.89).
- `ETH_N6_H2` & `ETH_N6_H6`: giữ **`M0`** (guard `M1`–`M3` cho kết quả giống hệt `M0`, không can thiệp vào lệnh mean-reversion).
- `BTC_N7_H6`: `M0` (+60.15, 50 lệnh, M2M 23.18) → **`M1`** (**+63.30**, 49 lệnh, giảm 2.0%, M2M 23.18).
- `ETH_N7_H2`: `M0` (+46.07, 75 lệnh, M2M 24.79) → **`M2`** (**+47.26**, 69 lệnh, giảm 8.0%, M2M 21.13).
- `ETH_N7_H4`: `M0` (+109.81, 67 lệnh, M2M 24.72) → **`M2`** (**+119.62**, 64 lệnh, giảm 4.5%, M2M 24.72).
- `BTC_N8_H6`: `M0` (+70.01, 137 lệnh, M2M 22.18) → **`M2`** (**+72.41**, 135 lệnh, giảm 1.5%, M2M 22.53).

## 4. Điểm Lưu Ý & Near-Misses
- **Cân bằng Long/Short:** 7/8 chiến lược có lãi trên **cả `BUY` và `SELL`**. Riêng `ETH_N6_H6` (BB fade khi `ER <= 0.33`) nghiêng mạnh về Long (`BUY +95.71`, `SELL -26.87`) — cần theo dõi kỹ hành vi SELL trên tập HOLD ở Bước 3.
- **Near-miss đáng chú ý:**
  - `N5 ETH-USDT H6` (`rr=2.5`, 70 lệnh, `DEV +74.13`, `VAL +12.68`, `DV +86.81`): đạt mọi cổng trừ `m2m_dd = 25.06` (vượt ngưỡng `25.00` đúng `$0.06` ở độ phân giải M1!). Thay bằng cấu hình `rr=2.0` (`ETH_N5_H6`, M2M `19.89`, sau `M2` đạt `+73.47`).
  - `N8 ETH-USDT H6` (vòng đầu `sl_max=0.035`): `DEV +138.76`, `VAL +12.89`, `DV +151.65`, nhưng `m2m_dd = 47.63` và `corr_port = 0.355` (vượt ngưỡng an toàn & độc lập); biến thể `BE=0.65` còn `m2m_dd = 29.15`.
  - `N6 BTC-USDT`: không có cấu hình nào vượt cả hai cổng `DEV PF >= 1.20` và `VAL PF >= 1.08` (cao nhất `H2` chỉ đạt `DEV -0.59 / VAL +14.89`).

## 5. Độ Nhạy ±15% TP/SL (DEV+VAL STRESS)

| Display ID | Base | `(0.85, 1.0)` | `(1.15, 1.0)` | `(1.0, 0.85)` | `(1.0, 1.15)` | Kết quả |
|---|---:|---:|---:|---:|---:|---|
| `BTC_N5_H6` | +53.18 | +54.47 | +66.68 | +29.67 | +37.99 | PASS |
| `ETH_N5_H6` | +73.47 | +54.36 | +90.59 | +69.30 | +77.95 | PASS |
| `ETH_N6_H2` | +33.33 | +21.45 | +38.22 | +18.30 | +28.99 | PASS |
| `ETH_N6_H6` | +68.84 | +64.31 | +60.21 | +33.98 | +50.25 | PASS |
| `BTC_N7_H6` | +63.30 | +41.76 | +69.51 | +69.14 | +52.39 | PASS |
| `ETH_N7_H2` | +47.26 | +36.77 | +55.32 | +27.61 | +49.99 | PASS |
| `ETH_N7_H4` | +119.62 | +95.31 | +139.37 | +104.44 | +105.89 | PASS |
| `BTC_N8_H6` | +72.41 | +24.66 | +37.88 | +77.89 | +76.56 | PASS |

## 6. Đường Dẫn Deliverables
- Module chiến lược & `SWING_STRATEGY_REGISTRY`: `research/v3_plus49_opt_and_new_lab/new_strategies_swing.py`
- Cấu hình đóng băng (cho Bước 3): `research/v3_plus49_opt_and_new_lab/new_swing_selected.json`
- Bảng kiểm toán đầy đủ (71 dòng): `research/v3_plus49_opt_and_new_lab/new_swing_results.csv`
- Báo cáo tóm tắt này: `research/v3_plus49_opt_and_new_lab/new_swing_summary.md`
