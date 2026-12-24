# Báo cáo tổng hợp: Tối ưu chiến lược PLUS49 & Xây dựng chiến lược mới khác biệt (nến đóng `15m`)

- **Thư mục nghiên cứu (chỉ ghi tại đây)**: [v3_plus49_opt_and_new_lab](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab)
- **Trạng thái repo gốc**: **0 file tracked bị sửa đổi** (`git status --short` chỉ có thư mục mới `research/v3_plus49_opt_and_new_lab/`). Không chạm `autotrade_v2/`, `autotrade_v3/live/`, `autotrade_v3/sim/`, `autotrade_v3/strategy/`, `research/v3_plus49_official/`, không gọi API sàn/DB.
- **Quy tắc dữ liệu đầu vào**: 100% chiến lược chỉ dùng **nến đóng `15m`** (`BTC-USDT`, `ETH-USDT`) và các khung tổng hợp **causal từ nến đóng `15m`** (`30m`, `H1`, `H2`, `H4`, `H6`, `H8`, `H12`, `D1` — chỉ xuất nến khi đủ bucket UTC). **Nến `1m` chỉ dùng để mô phỏng khớp lệnh, guard, TP/SL/BE/time-stop và M2M DD local.**
- **Kỷ luật tách dữ liệu 3 phần (Chống overfit)**:
  - `DEV`: `[2023-11-01, 2025-11-01)` UTC (24 tháng) — thiết kế & tối ưu.
  - `VAL`: `[2025-11-01, 2026-05-01)` UTC (6 tháng) — lọc & chọn ứng viên.
  - `HOLD`: `[2026-05-01, 2026-11-01)` UTC (6 tháng) — **giữ nguyên tuyệt đối không động tới** trong suốt quá trình tối ưu & tạo chiến lược mới; chỉ chạy kiểm định **1 lần duy nhất** trên cấu hình đã khóa.
- **Chuẩn mô phỏng**: `ALL_SIGNALS_PORTFOLIO`, vốn ban đầu `$1,000`, notional `$100/lệnh`, đòn bẩy BTC 100× / ETH 50×, `ambiguity_policy=CONSERVATIVE`, funding lịch sử 8h có dấu (`data/funding_3y/`), 3 kịch bản chi phí `IDEAL` (0 bps), `BASE` (2 bps/chiều), `STRESS` (5 bps/chiều), phí taker `0.05%` (maker `0.02%` cho lệnh limit `M3` khớp thụ động).

---

## 1. Kiểm định độ khớp (Parity) với bộ chuẩn `P3_PLUS49_GUARD17`

| Profile | Nguồn | Trades | Full Net ($) | PF | Closed DD ($) | M2M DD ($) | Max SL Streak | DEV Net | VAL Net | HOLD Net |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `IDEAL` | Official `PORTFOLIO_SUMMARY.csv` | 7,405 | 2,396.28 | 1.477 | 147.74 | 165.04 | 53 | 1,699.65 | 367.11 | 329.51 |
| `IDEAL` | Harness `P0_BASELINE_PLUS49` | 7,413 | 2,383.97 | 1.474 | 149.65 | 165.08 | 53 | 1,703.33 | 357.65 | 322.98 |
| `BASE` | Official `PORTFOLIO_SUMMARY.csv` | 7,405 | 2,148.92 | 1.418 | 160.22 | 177.01 | 53 | 1,543.50 | 323.10 | 282.32 |
| `BASE` | Harness `P0_BASELINE_PLUS49` | 7,413 | 2,131.00 | 1.413 | 162.13 | 177.01 | 53 | 1,541.58 | 313.66 | 275.76 |
| `STRESS` | Official `PORTFOLIO_SUMMARY.csv` | 7,405 | 1,649.17 | 1.307 | 184.97 | 202.13 | 53 | 1,227.93 | 232.25 | 188.99 |
| `STRESS` | Harness `P0_BASELINE_PLUS49` | 7,413 | 1,630.71 | 1.303 | 186.94 | 202.19 | 53 | 1,225.52 | 222.79 | 182.40 |

- Độ lệch chỉ `+0.11%` số lệnh và `−0.51%` (`IDEAL`) / `−0.83%` (`BASE`) / `−1.12%` (`STRESS`) Net PnL; `M2M DD` và `Max SL streak` khớp sát (BASE M2M DD khớp đúng `177.01`). Kiểm tra đối chiếu từng lệnh (`BTC_HY08` 272/272) cho thấy `fee_total`, `slippage_cost`, `entry_time_ms`, `exit_time_ms`, `exit_reason` khớp đến 15 chữ số thập phân; phần chênh nhỏ đến từ snapshot funding rate trong `data/funding_3y/`.
- Mọi so sánh trước–sau bên dưới đều dùng **cùng 1 harness (`P0_BASELINE_PLUS49`)** để đảm bảo công bằng tuyệt đối.

---

## 2. Kết quả tổng hợp danh mục (Full 3 năm + `HOLD` chưa chạm tới)

| Profile | Danh mục | #CL | Trades | Full Net ($) | Δ vs P0 | PF | Closed DD | M2M DD | Net / M2M | DEV Net | VAL Net | **HOLD Net (PF)** |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `IDEAL` | `P0_BASELINE_PLUS49` | 49 | 7,413 | 2,383.97 | — | 1.474 | 149.65 | 165.08 | 14.44 | 1,703.33 | 357.65 | 322.98 (1.37) |
| `IDEAL` | **`P1_OPT_EXISTING_49`** | **49** | **7,384** | **3,194.47** | **+810.50 (+34.0%)** | **1.632** | 151.52 | 177.01 | **18.05** | 2,273.63 | 529.68 | **391.16 (1.43)** |
| `IDEAL` | `P2_NEW_ONLY` | 12 | 1,268 | 769.28 | — | 1.457 | 55.07 | 61.19 | 12.57 | 594.35 | 183.50 | −8.56 (0.96) |
| `IDEAL` | `P0_BASE_PLUS_NEW` | 61 | 8,681 | 3,153.25 | +769.28 (+32.3%) | 1.469 | 190.75 | 211.20 | 14.93 | 2,297.68 | 541.15 | 314.41 (1.28) |
| `IDEAL` | `P3_COMBINED_OPT_PLUS_NEW` | 61 | 8,652 | 3,963.76 | +1,579.79 (+66.3%) | 1.588 | 196.45 | 218.53 | 18.14 | 2,867.98 | 713.18 | 382.60 (1.33) |
| `BASE` | `P0_BASELINE_PLUS49` | 49 | 7,413 | 2,131.00 | — | 1.413 | 162.13 | 177.01 | 12.04 | 1,541.58 | 313.66 | 275.76 (1.31) |
| `BASE` | **`P1_OPT_EXISTING_49`** | **49** | **7,384** | **2,909.13** | **+778.13 (+36.5%)** | **1.560** | **156.43** | 180.57 | **16.11** | 2,105.32 | 469.78 | **334.04 (1.36)** |
| `BASE` | `P2_NEW_ONLY` | 12 | 1,268 | 733.32 | — | 1.430 | 61.47 | 67.63 | 10.84 | 572.70 | 176.19 | −15.56 (0.94) |
| `BASE` | `P0_BASE_PLUS_NEW` | 61 | 8,681 | 2,864.32 | +733.32 (+34.4%) | 1.417 | 204.61 | 224.54 | 12.76 | 2,114.28 | 489.85 | 260.19 (1.23) |
| `BASE` | `P3_COMBINED_OPT_PLUS_NEW` | 61 | 8,652 | 3,642.45 | +1,511.45 (+70.9%) | 1.528 | 205.41 | 228.48 | 15.94 | 2,678.01 | 645.96 | 318.48 (1.27) |
| `STRESS` | `P0_BASELINE_PLUS49` | 49 | 7,413 | 1,630.71 | — | 1.303 | 186.94 | 202.19 | 8.07 | 1,225.52 | 222.79 | 182.40 (1.19) |
| `STRESS` | **`P1_OPT_EXISTING_49`** | **49** | **7,384** | **2,481.89** | **+851.18 (+52.2%)** | **1.460** | **181.22** | **204.19** | **12.15** | **1,820.48** | **417.51** | **243.90 (1.25)** |
| `STRESS` | `P2_NEW_ONLY` | 12 | 1,268 | 681.19 | — | 1.393 | 70.46 | 77.63 | 8.77 | 550.04 | 164.03 | −32.89 (0.87) |
| `STRESS` | `P0_BASE_PLUS_NEW` | 61 | 8,681 | 2,311.89 | +681.18 (+41.8%) | 1.325 | 233.28 | 253.61 | 9.12 | 1,775.57 | 386.82 | 149.51 (1.13) |
| `STRESS` | `P3_COMBINED_OPT_PLUS_NEW` | 61 | 8,652 | 3,163.08 | +1,532.37 (+94.0%) | 1.444 | 233.87 | 256.13 | 12.35 | 2,370.52 | 581.54 | 211.01 (1.17) |

---

## 3. Phân tích chi tiết Phần 1 — Tối ưu 49 chiến lược cũ (`P1_OPT_EXISTING_49`)

- **Tỷ lệ giữ lệnh toàn danh mục**: **7,384 / 7,413 = 99.61%** (chỉ giảm 29 lệnh trong suốt 3 năm).
- **Số chiến lược thay đổi**: **36 / 49** (`30/43` ở PRUNE23+TV20 và `6/6` ở ICT6). Tất cả 36 đều phải đồng thời cải thiện trên cả `DEV` lẫn `VAL` và vượt kiểm định độ nhạy ±15% TP/SL.
- **Kết quả theo nhóm (`STRESS`)**:

| Nhóm | Trades (B→A) | DEV Net (B→A) | VAL Net (B→A) | **HOLD Net (B→A)** | **Δ HOLD** | Full Net (B→A) | Δ Full |
|---|---:|---:|---:|---:|---:|---:|---:|
| **`PRUNE23`** (23) | 4,216 → 4,169 (98.9%) | 380.11 → 709.01 | 118.19 → 210.29 | **157.12 → 215.14** | **+58.02 (+36.9%)** | 655.42 → 1,134.44 | **+479.01 (+73.1%)** |
| **`ICT6`** (6) | 916 → 915 (99.9%) | 174.29 → 211.51 | 116.49 → 135.89 | **40.01 → 45.20** | **+5.19 (+13.0%)** | 330.79 → 392.60 | **+61.81 (+18.7%)** |
| **`TV20`** (20) | 2,281 → 2,300 (100.8%) | 671.12 → 899.96 | −11.89 → +71.34 | −14.73 → −16.44 | −1.71 | 644.50 → 954.86 | **+310.36 (+48.2%)** |
| **Tổng 49** | **7,413 → 7,384 (99.61%)** | **1,225.52 → 1,820.48** | **222.79 → 417.51** | **182.40 → 243.90** | **+61.50 (+33.7%)** | **1,630.71 → 2,481.89** | **+851.18 (+52.2%)** |

- **Cải thiện an toàn (`STRESS` Full 3Y)**:
  - Closed DD **giảm** `186.94 → 181.22` (`−3.1%`).
  - M2M DD gần như giữ nguyên `202.19 → 204.19` (`+1.0%`), nhưng **tỷ số `Net / M2M_DD` tăng vọt `8.07 → 12.15` (`+50.6%`)**.
  - Trong 36 chiến lược có thay đổi: **21 cải thiện trên HOLD**, 12 giảm trên HOLD, 3 không đổi.
  - **Các điểm sáng lớn nhất trên HOLD `STRESS`**: `BTC-USDT/C11` (**+$40.92**, HOLD PF 3.14), `ETH-USDT/C15` (**+$21.92**, HOLD PF 1.66), `ETH_A2` (**+$6.76**, đảo từ lỗ nhẹ thành +$6.04), `BTC-USDT/C7` (**+$6.66**), `TV08` (**+$5.53**), `TV12` (**+$5.31**), `TV14` (**+$4.21**), `TV20` (**+$4.07**).
  - **Điểm trừ lớn nhất cần lưu ý trên HOLD**: **`TV04`** (`−29.40 → −48.53`, delta `−$19.13` do đổi `M3→M1` và nới TP/SL trên chiến lược vốn đã âm ở VAL/HOLD).

Chi tiết từng chiến lược xem:
- [opt_prune23_tv20_summary.md](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/opt_prune23_tv20_summary.md) & [opt_prune23_tv20_config.json](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/opt_prune23_tv20_config.json)
- [opt_ict6_summary.md](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/opt_ict6_summary.md) & [opt_ict6_config.json](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/opt_ict6_config.json)

---

## 4. Phân tích chi tiết Phần 2 — 12 chiến lược mới khác biệt (`P2_NEW_ONLY`)

Tất cả 12 chiến lược đều vượt toàn bộ cổng kiểm định trên `DEV+VAL`, **độc lập chéo với nhau** (0 chiến lược bị loại bởi bước khử trùng liên agent `Pearson >= 0.55` hoặc `overlap >= 0.40`), và **12/12 PASS kiểm định causality truncation 3 năm**.

Tuy nhiên, khi mở khóa tập **`HOLD` (6 tháng chưa chạm tới)**, tổng `P2_NEW_ONLY` **bị sụt hiệu suất** (`IDEAL −$8.56`, `BASE −$15.56`, `STRESS −$32.89`, PF `0.87`). Đây là minh chứng rõ ràng của **selection bias** khi sàng lọc nhiều cấu hình ứng viên trên `DEV+VAL` rồi kỳ vọng toàn bộ sẽ giữ phong độ ở giai đoạn mới.

| Nhóm | Display ID | TF / Guard | Trades (3Y) | DEV STRESS | VAL STRESS | **HOLD STRESS (PF)** | Full STRESS (PF) | Full M2M DD | Corr vs P0 | Max Corr vs 49 | Causality 3Y |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| Intraday | `N2_ETH_H2_LB48` | `H2` / `M3` | 175 | +69.53 | +8.87 | **+17.61 (1.65)** | +96.00 (1.36) | 23.80 | **−0.138** | 0.033 | PASS |
| Swing | `ETH_N6_H2` | `H2` / `M0` | 85 | +15.00 | +18.33 | **+10.26 (1.71)** | +43.59 (1.49) | 14.08 | **−0.029** | 0.055 | PASS |
| Swing | `ETH_N6_H6` | `H6` / `M0` | 176 | +62.42 | +6.42 | **+9.76 (1.25)** | +78.60 (1.26) | 22.77 | **−0.005** | 0.105 | PASS |
| Swing | `ETH_N7_H4` | `H4` / `M2` | 82 | +89.53 | +30.09 | **+4.86 (1.18)** | +124.48 (2.00) | 24.72 | +0.293 | 0.246 | PASS |
| Swing | `BTC_N7_H6` | `H6` / `M1` | 56 | +31.40 | +31.90 | **+0.02 (1.00)** | +63.32 (1.74) | 23.18 | +0.138 | 0.174 | PASS |
| Intraday | `N3_BTC_H2_BBKC12` | `H2` / `M1` | 77 | +30.01 | +1.18 | −3.87 (0.63) | +27.31 (1.36) | 18.26 | +0.162 | 0.155 | PASS |
| Intraday | `N3_ETH_H2_BBKC12` | `H2` / `M3` | 78 | +20.79 | +19.88 | −4.57 (0.77) | +36.10 (1.35) | 20.50 | +0.195 | 0.174 | PASS |
| Swing | `BTC_N5_H6` | `H6` / `M3` | 79 | +49.99 | +3.18 | −6.36 (0.57) | +46.81 (1.38) | 18.87 | +0.162 | 0.149 | PASS |
| Swing | `BTC_N8_H6` | `H6` / `M2` | 160 | +59.32 | +13.09 | −12.21 (0.58) | +60.20 (1.31) | 27.79 | +0.306 | 0.338 | PASS |
| Swing | `ETH_N5_H6` | `H6` / `M2` | 75 | +57.24 | +16.24 | −12.89 (0.26) | +60.59 (1.47) | 19.89 | +0.168 | 0.161 | PASS |
| Swing | `ETH_N7_H2` | `H2` / `M2` | 80 | +37.10 | +10.16 | −16.47 (0.14) | +30.79 (1.29) | 24.18 | +0.204 | 0.236 | PASS |
| Intraday | `N4_BTC_H1_RSI4` | `H1` / `M2` | 145 | +27.73 | +4.69 | −19.03 (0.30) | +13.39 (1.10) | 36.53 | +0.059 | 0.158 | PASS |

- **Quan sát cấu trúc rất có giá trị**:
  - **Nhóm đảo chiều / quét thanh khoản / mean-reversion** (`N2_ETH_H2_LB48`, `ETH_N6_H2`, `ETH_N6_H6`) — có tương quan **âm hoặc gần 0** với danh mục trend-following `PLUS49` (`−0.138`, `−0.029`, `−0.005`) — đều giữ phong độ dương trên cả 3 giai đoạn (`DEV`, `VAL`, `HOLD`)!
  - **Nhóm breakout mới** (`N3`, `N5`, `N8`) đều đồng loạt âm nhẹ trên `HOLD`, do 6 tháng `2026-05 → 2026-11` không thuận lợi cho breakout khung `H2/H6` (và bản thân `TV20` cũng hơi yếu ở giai đoạn này).
- **Cảnh báo chống rò rỉ dữ liệu**: Không chọn ngược 5 chiến lược dương trên `HOLD` rồi coi là đã pass OOS! Mọi đánh giá `P2_NEW_ONLY` ở trên giữ nguyên trung thực 12 chiến lược đã khóa từ `DEV+VAL`.

Chi tiết từng họ chiến lược mới xem:
- [new_intraday_summary.md](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/new_intraday_summary.md) & [new_strategies_intraday.py](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/new_strategies_intraday.py)
- [new_swing_summary.md](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/new_swing_summary.md) & [new_strategies_swing.py](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/new_strategies_swing.py)

---

## 5. Kết luận & Khuyến nghị (theo đúng chuẩn governance)

1. **Ứng viên ưu tiên cao nhất để Owner xét nghiệm thu (forward / shadow test tiếp theo)**: **`P1_OPT_EXISTING_49`**
   - Tăng **PnL ròng mạnh trên cả 3 giai đoạn** (`STRESS` Full **+52.2%**, `BASE` **+36.5%**, `HOLD` chưa chạm tới **+33.7%**).
   - **Giữ 99.61% số lệnh** (`7,384 / 7,413`).
   - **An toàn hơn**: `Closed DD` giảm, `Net / M2M_DD` tăng **+50.6%** (`8.07 → 12.15` ở `STRESS`).
   - **Lưu ý bảo thủ trước khi áp dụng live**: Nên giữ nguyên `TV04` (hoặc kiểm tra riêng trong shadow mode) vì cấu hình tối ưu của `TV04` sụt mạnh trên `HOLD` (`−$19.13`). Ngoài ra cần kiểm tra tương thích rolling window với bộ lọc `NO_H4_ATR_Q90` của `ETH-USDT/7` và cơ chế `BE` / `max_bars_held` trong `live/l3_execution.py` khi Owner quyết định triển khai.
2. **Chiến lược mới khác biệt (`P2_NEW_ONLY`)**: **Chưa khuyến nghị ghép cả 12 chiến lược vào live** vì tổng `HOLD` âm nhẹ (`−$32.89 STRESS`). Đề xuất đưa **nhóm phòng hộ tương quan âm/0** (`N2_ETH_H2_LB48`, `ETH_N6_H2`, `ETH_N6_H6` — cùng `ETH_N7_H4` nếu muốn theo dõi) vào **shadow/paper test trên dữ liệu forward mới từ `2026-11-01` trở đi** như một giả thuyết độc lập mới.

---

## 6. Danh mục tệp kết quả đã lưu

Tất cả nằm trong `D:\AutoTrade_dashboard_monthly\research\v3_plus49_opt_and_new_lab\`:
- [backtest_harness.py](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/backtest_harness.py) — Harness M15→HTF causal + mô phỏng M1/guard/BE/time-stop/funding/M2M DD.
- [extract_baseline_signals.py](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/extract_baseline_signals.py) & [verify_baseline_parity.py](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/verify_baseline_parity.py).
- [evaluate_final_portfolio.py](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/evaluate_final_portfolio.py) — script lắp ghép danh mục, dedup, causality 3Y & kiểm định HOLD.
- [FINAL_PORTFOLIO_COMPARISON.csv](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/FINAL_PORTFOLIO_COMPARISON.csv)
- [FINAL_PER_STRATEGY_DELTA.csv](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/FINAL_PER_STRATEGY_DELTA.csv)
- [FINAL_INDEPENDENCE_AUDIT.csv](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/FINAL_INDEPENDENCE_AUDIT.csv)
- [FINAL_DEDUP_NEW_MATRIX.csv](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/FINAL_DEDUP_NEW_MATRIX.csv)
- [FINAL_TRADE_LEDGER.parquet](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/FINAL_TRADE_LEDGER.parquet)
- [FINAL_META.json](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/FINAL_META.json)
